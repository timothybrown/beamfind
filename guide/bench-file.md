# The bench file

The service reads `~/.config/beamfind/bench.toml` at start-up. The limits tools update the file and the running service without a restart. You can also [edit it yourself](#editing-the-file-by-hand). Unknown keys are errors.

```toml
# Optional. The default holds the journal, audit log, leases and bench history.
# state_dir = "~/.local/state/beamfind"

[units.supply]
driver = "keithley2230"
usb_serial = "1234567"          # the USB device's serial number
instrument_serial = "1234567"   # the third field of *IDN?
fixture_revision = 1            # your own record of which setup this describes
wiring_date = 2026-12-09        # when you declared the wiring below (required)

[units.supply.limits]
CH1 = { volts = 5.5, amps = 0.5 }
CH2 = { volts = "none", amps = "none" }
CH3 = { volts = 3.6, amps = 0.3, supply_volts_cap = true }
"V1+V2" = { volts = 0, amps = 0 }
"I1+I2" = { volts = 0, amps = 0 }

[units.supply.wiring]
CH1 = "10 Ω load through the DMM's A input; DMM V across the load"
CH2 = "nothing"
CH3 = "nothing"
```

- **Names.** Each instrument takes its name from its table key. Use 2 to 16 lowercase letters and digits, starting with a letter, and not `bench`, `capture`, `command` or `job`. Its tools are named `<instrument>_<tool>`, so the supply's are `supply_status`, `supply_output_on` and so on.
- **Serials.** `usb_serial` is what the USB device reports. `instrument_serial` is the third field of the instrument's `*IDN?` reply. Use `bench_scan` to find the USB serial. The two serials can differ. Two entries can't have the same `driver` and `instrument_serial`. If it's nothing but zeros, as on every HP 34401A, two instruments without outputs have to differ in the cable instead.
- **A timer for every turn-on.** Claude sets a timer only if you ask for one. If you want one each time, add `timer_default_s = 3600` to a supply, a generator or a load: every turn-on that you give no other time then ends after that many seconds. If you don't want it any more, tell Claude, or take the line out.
- **Meter.** The [five-instrument example](../deploy/bench.example.toml)'s `[units.meter]` uses `driver = "fluke45"`. Take `usb_vid`, `usb_pid` and `usb_serial` from the cable and `instrument_serial` from the meter. Match `baud`, `data_bits`, `parity`, `stop_bits` and `flow_control` to the meter. Set `flow_control = "none"`. A meter takes no output limits or timer. **A Keysight 34461A** connects by USB, so it takes none of the cable and line fields: `driver = "keysight34461a"`, `usb_serial`, `instrument_serial`, `current_jack` as `"3A"`, `"10A"` or `"none"`, `unconfirmed = true`, and a wiring table with `volts`, `current` and `vm_comp`, the rear connector that [pulses after each measurement](meter.md#the-keysight-34461a). **A Siglent SDM** has the same fields with `driver = "siglent_sdm"`, and `current_jack` as `"10A"` or `"none"`: it has one amps jack.
- **Scope.** The same example adds `[units.scope]` with `driver = "tek_mso2000"`, placeholder serials and a dated wiring table. The scope takes no limits. A Rigol DS1000Z or DS1000Z-E has `driver = "rigol_ds1000z"`, a DHO800 or DHO900 `driver = "rigol_dho800"`, and one with a generator (an S model) the same name with `_s` at its end. An MSO5000 has `driver = "rigol_mso5000"`, or `"rigol_mso5000_s"` with its [generator option](rigol-mso5000.md#first-does-it-have-a-generator), and an MHO900 `driver = "rigol_mho900"`, or `"rigol_mho900_s"` with [that option](rigol-mho900.md#first-does-it-have-a-generator) and for an MHO98. A Siglent SDS800X HD, 1000X HD, 2000X HD or 2000X Plus has `driver = "siglent_sds"`, and an SDS1000X-E or SDS1000X-U `driver = "siglent_sds1000xe"`. A Keysight InfiniiVision 2000 X, 3000 X or 3000T has `driver = "keysight_infiniivision"`, or `"keysight_infiniivision_s"` with [its generator option](keysight-infiniivision.md#first-does-it-have-a-generator). All of these need `unconfirmed = true`. Before connecting the supply to scope CH2, set safe supply limits and update both wiring tables.
- **Generator.** The same example's `[units.afg]` uses `driver = "tek_afg"`. Check [both connections and the declared load](#generator-wiring-and-limits). A Siglent SDG2000X or SDG1000X has [an entry of its own kind](#a-siglent-sdg), and so has a [Rigol DG1000Z](#a-rigol-dg1000z), which is a DG800's and DG900's too. A Keysight 33210A or 33220A has [one as well](#a-keysight-33210a-or-33220a).
- **Load.** The same example's `[units.load]` uses `driver = "owon_oel"` and `usb_port` in place of `usb_serial`. See [load limits and USB port](#load-limits-and-usb-port). A BK Precision 8500 or ITECH IT8500+ has [an entry of its own kind](#a-bk-8500-or-itech-it8500).
- **Rigol supply.** A DP832, DP822 or DP821 has [an entry of its own kind](#limits-for-a-rigol-dp800).
- **Korad supply.** A [Korad KA3005P or one of its kin](korad-ka3005p.md) has `driver = "korad_ka"` and needs `unconfirmed = true`. It has the cable and line fields of a meter, with `usb_port` in place of `usb_serial`, since two of these supplies can have the same number there: 9600 baud, 8 data bits, no parity, 1 stop bit, no flow control. An older one has its name in place of `instrument_serial`, such as `"KORAD/KA3005P/V2.0"`, and only one with that name can be in the file. Its limits are `volts` and `amps` for `CH1`.
- **OWON supply.** An [OWON SPE or a Kiprim DC310S](owon-spe.md) has `driver = "owon_spe"` and needs `unconfirmed = true`. It has the cable and line fields of a meter, with `usb_port` in place of `usb_serial`, since its USB chip gives no number: 115200 baud, 8 data bits, no parity, 1 stop bit, no flow control. Its limits are for `CH1`, and can ask for both of its [shutoffs](owon-spe.md#its-two-shutoffs).
- **Siglent supply.** A [Siglent SPD3303X or SPD3303X-E](siglent-spd3303x.md) has `driver = "siglent_spd"`, `usb_serial` and `instrument_serial`, and needs `unconfirmed = true`. Its limits are `volts` and `amps` for `CH1` and `CH2`. Leave CH3 out of them, and say in `wiring` what's on it, since a stop sends it an OFF too. An [SPD1305X or SPD1168X](siglent-spd1000x.md) has `driver = "siglent_spd1000x"` and `CH1` alone.
- **HP or Agilent 66xx supply.** It's [behind a network adapter](#an-instrument-behind-a-network-adapter), with `limits` and `wiring` for its one output, `CH1`. **With a battery on it, leave `supply_volts_cap` out:** [its page](hp66xx.md#with-a-battery-on-it) says why.
- **HP E3631A supply.** It's on a serial cable or behind a network adapter, and has [an entry of its own kind](#an-hp-e3631a) for each. Its outputs are `P6V`, `P25V` and `N25V`.
- **Supply channels.** List all three channels for a 2230. For a 2220, keep CH1 and CH2 and remove CH3 from both limits and wiring.
- **Combined outputs.** Both Keithley layouts require the quoted `V1+V2` and `I1+I2` limits rows. They accept no hardware cap. Use `supply_limits_raise` to raise their limits.
- **Supply high-voltage line.** Each supply row's optional `high_voltage_v` defaults to 30 V. Set it to a number at least zero or to `"none"` for the row's rated voltage. Lower it with `supply_limits_lower` to require [confirmation](supply.md#the-high-voltage-line) more often. Raising it or setting it to `"none"` needs approval through `supply_limits_raise`.
- **Supply limits.** Give both `volts` and `amps` for each channel. Each can be a number from zero through the channel's rating or the exact string `"none"`. Beamfind checks setpoints against these limits. The supply's current setpoint is separate from the bench limit on what you can set.
- **Wiring** is your note of what each channel is connected to, in your own words. Beamfind can't see a wire, so it quotes a note with its date. `wiring_date` is the date of all of an instrument's notes. One that was corrected later has its own date in `wiring_dates`, which Beamfind writes. Beamfind then says "As Claude noted on" that date, until you approve another text for it. If you change such a note by hand, take its date out of `wiring_dates`. `fixture_revision` is your record of which setup the limits and the notes describe. For a meter, `current_jack` is what a DMM4020's or 8808A's [readings in current](meter.md#measure-current) are compared with. Update all of them, and the limits, whenever you rewire.
- **`unconfirmed = true`** says that you accept an instrument whose commands come from its manual, on a model and firmware that [nobody has confirmed](safety.md#an-instrument-that-nobody-has-confirmed). **That includes its turn-off, so keep the panel in reach.** The line covers a later firmware too, as long as nobody has confirmed that one. Without it, such an instrument takes no call but a turn-off. `bench_identify` tells you if yours needs the line, and Claude asks you before adding it. Leave it out for any other instrument: there an add with it is refused, and in a file you edit by hand it does nothing. A change to it takes effect at the next restart.
- **`socket_path`** (optional, top level) is used only when the service runs without socket activation, as with the simulator.

## Generator wiring and limits

Replace both serials below. Take `usb_serial` from `bench_scan` and `instrument_serial` from the generator's label or menus. Record the actual destination of each output, even if it's disconnected.

```toml
[units.afg]
driver = "tek_afg"
usb_serial = "1234567"
instrument_serial = "7654321"
wiring_date = 2026-12-20

[units.afg.limits]
CH1 = { high = 1, low = -1, load = "high_z" }

[units.afg.wiring]
CH1 = "scope CH1"
TRIGGER_OUT = "scope CH3"
```

**Use `load = "high_z"` unless you've confirmed a 50 Ω termination at the receiving end.** For that termination use `load = 50`. The AFG2021 has a 50 Ω source. The load setting scales the displayed voltage without changing the circuit. Declaring 50 Ω for a high-impedance input can put twice the displayed voltage on it. Connect Trigger Out only to an input that can take 3.5 V, or 5 V on an AFG3021B. <!-- untested: afg3000-trigger-out -->

Set `low` and `high` to the lowest and highest safe peak voltages at the declared load. The table above gives **CH1 −1 V to +1 V at High Z**. The [example bench](../deploy/bench.example.toml) uses a narrower range, **CH1 −0.5 V to +1 V at High Z**. Each `"none"` allows that end of the full rated window. With both ends set to `"none"`, that's ±10 V at High Z or ±5 V at 50 Ω (Tektronix *AFG2021 Quick Start User Manual*, 071-2926-00, pp. 21 and 59).

When adding the generator, have Claude pass the driver and limits to `bench_file_read` in `proposed`, then copy its `shown` list into `bench_file_edit` alongside `after`. Check both signs and the load in the prompt. For later changes use the [limits tools](#changing-limits-through-beamfind).

### A Siglent SDG

It has two channels, each with its own limits and load, and no Trigger Out. This one is on its [network port](#an-instrument-on-its-own-network-port):

```toml
[units.gen]
driver = "siglent_sdg"
address = "192.0.2.30"               # the generator's own IPv4 address, not a name
instrument_serial = "1234567"        # third in its *IDN? reply
unconfirmed = true                   # you accept that nobody has confirmed this driver
wiring_date = 2026-12-27

[units.gen.limits]
CH1 = { high = 1, low = -1, load = "high_z" }
CH2 = { high = 3.3, low = 0, load = "high_z" }

[units.gen.wiring]
CH1 = "scope CH1"
CH2 = "nothing"
AUX_OUT = "nothing"                  # Aux In/Out on the back
CLOCK_OUT = "nothing"                # 10 MHz In/Out on the back
```

Over USB it has `usb_serial` in place of `address`. **The two sockets on the back can be live with both outputs off,** so connect them only to inputs that can take 5 V. <!-- untested: sdg-rear-sockets --> With both ends set to `"none"`, a channel's range is ±10 V at High Z or ±5 V at 50 Ω. What's said above about `load` holds here too, for each channel: `"high_z"`, or 50 to 100,000 ohms. [Its page](siglent-sdg.md) has the rest.

### A Rigol DG1000Z

It has two channels too, each with its own limits and load, and three sockets on the back. This one is on its [network port](#an-instrument-on-its-own-network-port):

```toml
[units.gen]
driver = "rigol_dg1000z"
address = "192.0.2.40"               # the generator's own IPv4 address, not a name
instrument_serial = "1234567"        # third in its *IDN? reply
unconfirmed = true                   # you accept that nobody has confirmed this driver
wiring_date = 2026-12-27

[units.gen.limits]
CH1 = { high = 1, low = -1, load = "high_z" }
CH2 = { high = 3.3, low = 0, load = "high_z" }

[units.gen.wiring]
CH1 = "scope CH1"
CH2 = "nothing"
SYNC1 = "nothing"                    # CH1/Sync/Ext Mod/Trig/FSK on the back
SYNC2 = "nothing"                    # CH2/Sync/Ext Mod/Trig/FSK on the back
CLOCK_OUT = "nothing"                # 10MHz In/Out on the back
```

Over USB it has `usb_serial` in place of `address`. **The three sockets on the back can be live with both outputs off,** so connect them only to inputs that can take 5 V. <!-- untested: dg1000z-rear-sockets --> `load` is `"high_z"` or whole ohms, from 1 to 10,000. With both ends set to `"none"`, a channel's range is ±10 V at High Z or ±5 V at 50 Ω. If there's a PA1011 amplifier behind a channel, write that into its `wiring`: Beamfind can't see it. [Its page](rigol-dg1000z.md) has the rest.

**For a [Rigol DG800 or DG900](rigol-dg800.md),** `driver` is `"rigol_dg800"`, and the rest is the same, over USB or with a USB network adapter. A DG811, DG821 or DG831 has limits for `CH1` alone, unless Rigol's option has added CH2.

### A Keysight 33210A or 33220A

It has one channel, and a Sync socket that's live from the factory. This one is on USB:

```toml
[units.gen]
driver = "keysight33220a"
usb_serial = "MY1234567"
instrument_serial = "MY1234567"      # third in its *IDN? reply
unconfirmed = true                   # you accept that nobody has confirmed this driver
wiring_date = 2026-12-30

[units.gen.limits]
CH1 = { high = 3.3, low = 0, load = "high_z" }

[units.gen.wiring]
CH1 = "scope CH1"
SYNC = "scope external trigger"      # Sync at the front
TRIGGER_OUT = "nothing"              # Trig In/Out at the back
CLOCK_OUT = "nothing"                # 10 MHz Out at the back, with option 001
```

On its [network port](#an-instrument-on-its-own-network-port) it has `address` in place of `usb_serial`, and [behind an adapter](#an-instrument-behind-a-network-adapter) `address`, `link` and `gateway_serial` in place of both serial numbers. `load` is `"high_z"`, or 1 to 10,000 ohms. [Its page](keysight33220a.md) has the rest.

## Load limits and USB port

```toml
[units.load]
driver = "owon_oel"
usb_port = "1-2"                # the USB port the load is plugged in to
usb_vid = "1a86"
usb_pid = "7523"
instrument_serial = "1234567"   # the load's own serial number
baud = 115200
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
wiring_date = 2026-12-21        # the date you checked the wiring below

[units.load.limits]
INPUT = { volts = 30, amps = 2, watts = 30 }

[units.load.wiring]
INPUT = "supply CH1"
```

**The port.** Copy `usb_path`, `vid` and `pid` from `bench_scan` into `usb_port`, `usb_vid` and `usb_pid`. Use the line settings above. If you move the cable to another USB port, the load reads as not plugged in. The simplest fix is to put it back. To keep the new port, run `bench_scan` to see which one it is, have Claude ask the load there who it is with `bench_identify_port`, and change `usb_port` with `bench_file_edit`. Then call `bench_restart`, which says that it couldn't reach the load at the old port. If the input last read on or a timer is pending, it refuses. Check at the load's panel that its input is off, then do the whole-bench checks before [forcing the restart](install.md#forcing-a-restart).

**[The rear port](load.md#its-rear-port).** With a USB-RS232 cable there, `usb_vid` and `usb_pid` are the cable's, such as `"0403"` and `"6001"`. If the cable has a USB serial number, give that as `usb_serial` in place of `usb_port`. The rest stays the same.

**The limits.** All three are required. Each is a number above 0 and at most the model's rating, or `"none"` for that rating.

- `volts` is the most the source may show at the load's input.
- `amps` is the highest current you can approve, and the highest the load's current shutoff is set to. **It isn't a ceiling on the current itself:** more can flow before the load shuts off, so limit the source too.
- `watts` is the same for power.

Beamfind refuses to turn the input on beyond these, and never sets the load's shutoff settings above them. The bench limits alone don't change anything on the load. Shutoff settings are rounded down to whole millivolts, milliamps and milliwatts, and each must be at least one step. A `"none"` becomes a number once Beamfind has identified the load. A number above the model's rating is taken for a mistake: Beamfind won't turn the input on until you've said which limit you want, and turning it off always works.

## A BK 8500 or ITECH IT8500+

**Look at [its page](bk-8500.md#read-this-first) before you plug in a cable:** an ordinary RS-232 cable can damage it. The entry is like the OWON's above, with these differences:

```toml
[units.load]
driver = "bk_8500"              # or "itech_it8500"
usb_port = "1-2"                # the USB port that its adapter is plugged in to
usb_vid = "067b"                # these two are the adapter's, from bench_scan
usb_pid = "2303"
instrument_serial = "1234567"   # the load's own serial number
baud = 9600                     # as in the load's menu
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
unconfirmed = true              # nobody has confirmed it yet, and you accept that
wiring_date = 2026-12-27        # the date you checked the wiring below

[units.load.limits]
INPUT = { volts = 6, amps = 0.5, watts = 3 }

[units.load.wiring]
INPUT = "supply CH1"
```

- **If the adapter has a USB serial number,** the entry has `usb_serial` in place of `usb_port`. Claude puts in whichever it has.
- **`baud`** is 4800, 9600, 19200 or 38400. The other four line settings are always these.
- **The limits** bound what you can approve, as for the OWON. **They don't all make the load shut off:** a BK holds at its amps and watts and goes on drawing, and an ITECH at its watts. So limit the source too. They're rounded down to 0.01 V, to 0.001 A or 0.01 A by the model, and to 0.001 W on a BK or 0.01 W on an ITECH.
- **`unconfirmed = true`** has to be there until somebody has [confirmed your model and firmware](safety.md#an-instrument-that-nobody-has-confirmed).

## Limits for a Rigol DP800

Start from the [small example](../deploy/examples/supply-rigol.toml). It's for a DP832. For a DP822 or DP821, take CH3 out of both tables. A DP822's CH2 is rated for 5 V, so give it at most that.

```toml
[units.supply]
driver = "rigol_dp800"
usb_serial = "2345678"          # the USB device's serial number
instrument_serial = "2345678"   # the supply's own
wiring_date = 2026-12-24        # the date you checked the wiring below
unconfirmed = true              # you accept that nobody has tried this on a real one

[units.supply.limits]
CH1 = { volts = 6, amps = 1, supply_volts_cap = true, supply_amps_cap = true }
CH2 = { volts = 6, amps = 1, supply_volts_cap = true, supply_amps_cap = true }
CH3 = { volts = 5, amps = 1 }

[units.supply.wiring]
CH1 = "nothing"
CH2 = "nothing"
CH3 = "nothing"
```

- **`volts` and `amps`** are the most Claude can set and turn on. `"none"` allows the output's rating. An output with a limit above its rating isn't turned on until you've lowered it. There are no rows for combined outputs. If you've wired two together, choose limits whose sum is safe. On a DP832 Rigol allows only CH1 with CH2 or with CH3 (UGH04109-1110, p. 2-8).
- **`supply_volts_cap` and `supply_amps_cap`** ask for the supply's own shutoffs, which the panel calls OVP and OCP. Each needs a number as its limit. Beamfind sets them to your limits as it turns an output on, and never loosens a tighter one.
  - **They can act early or late,** by up to 0.5% and 0.5 V or 0.5 A. So leave about 1 V of room above the voltage you use. [The Rigol page](rigol-dp800.md#the-supplys-own-shutoffs) has the rest.
  - **They aren't the Keithley's cap,** which bounds the voltage that can be set. These turn the output off.
- **`high_voltage_v`** is the voltage above which a prompt says so in a line of its own. It's 30 V unless you give another.

Change limits with `supply_limits_lower` and `supply_limits_raise`, as [below](#changing-limits-through-beamfind). Neither changes anything on the supply. [The Rigol page](rigol-dp800.md#limits) has the rest.

## The parts of a relay switch

An [HP 3488A](hp3488a.md) has relays instead of channels. Its `parts` say what's wired, in your words, and `switch_select` moves them by those names. **A relay that no part names is never closed.**

```toml
[units.switch]
driver = "hp3488a"
address = "192.0.2.10"
link = "gpib0,9"
gateway_serial = "0123456789ABCDEF"
wiring_date = 2026-12-28

[units.switch.parts]
meter = { common = "3456A volts input", positions = { "+6 V" = "306", "+18 V" = "307" } }
reset = { relay = "205", joins = "the board's reset pin to ground" }
```

- **A selector** has `common`, what's on the shared terminal, and `positions`, each with its relay. `none` is there by itself.
- **A single relay** has `relay` and `joins`, the two things that it connects.
- **A relay's number** is the slot, 1 to 5, then two digits for the channel, always in quotes. On a 44471A a position can have a list of them.
- **A relay is in one part only,** and one common makes one part, on one card. Two parts with the same words in `common` are refused. If a part doesn't fit the card that's in the slot, it isn't moved, and `switch_status` says why.
- **It needs no `wiring`,** and it can start with no parts. Claude adds, changes and takes out each part with `bench_file_edit`. Check the old and the new line in the prompt, and change `wiring_date` too.

## An instrument on its own network port

The [Keysight 34460A, 34461A, 34465A and 34470A](meter.md#the-keysight-34461a) and the [Siglent SDM](siglent-sdm.md#connect-it) meters, the [Tektronix MSO/DPO2000 and 2000B scopes](scope.md#over-your-network), the [Rigol DS1000Z, DS1000Z-E](rigol-ds1000z.md#usb-or-network), [DHO800 and DHO900](rigol-dho800.md#usb-or-network) , [MSO5000](rigol-mso5000.md#usb-or-network) and [MHO900 scopes](rigol-mho900.md#usb-or-network), the [Tektronix AFG2021 and AFG3021B generators](generator.md#over-your-network-or-gpib), the [Siglent SDG2000X and SDG1000X generators](siglent-sdg.md#connect-it), the [Rigol DG1000Z generators](rigol-dg1000z.md#connect-it) and the [Rigol DP800 supplies](rigol-dp800.md#over-your-network) can be reached by their own network port in place of USB. A Tektronix scope needs the DPO2CONN module for that, an AFG2021 option GL, and a DP800 without an A Rigol's LAN option. For a DP800, use USB if you can. The instrument has to speak VXI-11, as these do. The entry then looks like this:

```toml
[units.meter]
driver = "keysight34461a"
address = "192.0.2.20"               # the meter's own IPv4 address, not a name
instrument_serial = "MY1234567"      # third in its *IDN? reply
current_jack = "none"
unconfirmed = true                   # you accept that nobody has confirmed this driver
wiring_date = 2026-12-26

[units.meter.wiring]
volts = "supply CH1"
current = "nothing"
vm_comp = "nothing"
```

- **For a Siglent SDM meter,** `driver` is `"siglent_sdm"`, and `current_jack` is `"10A"` or `"none"`. The rest is as above. <!-- untested: sdm-network -->
- **For a Tektronix scope,** `driver` is `"tek_mso2000"` and `[units.scope.wiring]` is as over USB. Leave out `current_jack`, and `unconfirmed` too, since the scopes' driver has been confirmed over USB. Nobody has tried it over the network yet, and a notice says so. <!-- untested: mso2000-network -->
- **For a Rigol DHO800 or DHO900,** `driver` is `"rigol_dho800"`, or `"rigol_dho800_s"` for a DHO914S or DHO924S, with `unconfirmed = true` and `[units.scope.wiring]` as over USB. Leave out `current_jack`. A DS1000Z's or DS1000Z-E's entry is the same with `"rigol_ds1000z"`, or `"rigol_ds1000z_s"` for an S model. Unplug its USB cable first. An MSO5000's has `"rigol_mso5000"` and an MHO900's `"rigol_mho900"`, each with `_s` at its end for a generator. <!-- untested: ds1000z-network -->
- **For a generator,** `driver` is `"tek_afg"` or `"tek_afg3000"`, and its limits and wiring are [as over USB](#generator-wiring-and-limits). Leave out `current_jack`. An AFG3021B needs `unconfirmed = true`, as over USB. An AFG2021 takes none, since its driver has been confirmed over USB. Nobody has tried it over the network yet, its turn-off included: a notice says so, and you stay near its panel. <!-- untested: afg2021-links -->
- **For a Siglent SDG,** [its entry](#a-siglent-sdg) is further up. We suggest its network port over USB. <!-- untested: sdg-network-first -->
- **For a Rigol DG1000Z,** [its entry](#a-rigol-dg1000z) is there too. Take whichever of the two you like. A DG800 or DG900 takes USB, or a USB network adapter.
- **For a Keysight 33210A or 33220A,** [its entry](#a-keysight-33210a-or-33220a) is there as well. <!-- untested: k33220a-network -->
- **An instrument whose serial number is nothing but zeros** can't be here: Beamfind couldn't tell it from another one that gets its address later. Use USB, or an adapter.
- **For a Rigol DP800,** use USB if you can: [its page](rigol-dp800.md#over-your-network) says why. If not, `driver` is `"rigol_dp800"`, with [`unconfirmed`, limits and wiring](#limits-for-a-rigol-dp800) as over USB. Leave out `current_jack`.
- **Claude adds it with you.** Have its IPv4 address ready, from its network menu. Claude Code asks you before Beamfind connects.
- **Everybody on your network can operate it too, from another program or its web page, without a password and without Beamfind's prompts. They can turn a generator or a supply on.** Keep it on a network you trust, and don't make it reachable from the internet.
- **Give it a fixed address,** in your router or on the instrument. If its address changes, tell Claude the new one. If another instrument gets the old one, Beamfind asks that one who it is, and nothing else.
- **Other programs can use it between Beamfind's calls,** unless it allows only one connection at a time: Beamfind keeps one open while it runs. During a call Beamfind asks for its lock, which stops only other VXI-11 programs, and not on every instrument. If another program changes a setting while Beamfind holds the instrument, up to 3 minutes after a setting of its own, Beamfind takes that for somebody at the panel: approve `bench_reclaim` to go on. On a generator or a Rigol supply it doesn't notice.
- **Use one way at a time,** USB or network. A second entry for the same instrument is refused.
- **No USB field, line setting, `link` or `gateway_serial`** goes with these.

## An instrument behind a network adapter

An old instrument on a GPIB bus can be reached through an adapter that speaks VXI-11 on your network. For now that's Tektronix's [AFG3021B, and AFG2021 with option GL](generator.md#over-your-network-or-gpib), Keysight's [33210A and 33220A](keysight33220a.md#connect-it), HP's and Agilent's [66xx supplies](hp66xx.md) and [E3631A supply](hp-e3631a.md), the [HP 34401A](meter.md#the-hp-34401a), [HP 3456A](meter.md#the-hp-3456a-behind-a-network-adapter), [HP 3457A](meter.md#the-hp-3457a-behind-a-network-adapter), [HP 3478A](meter.md#the-hp-3478a-behind-a-network-adapter), [Keithley 2000](keithley-2000.md) and [Keithley 197, 175, 195 and 195A](keithley-197-195.md) meters, the [HP 5335A](counter.md) counter, Tektronix's [TDS 540C, 754C and 784C](tek-tds.md) and [2445B, 2455B, 2465B and 2467B](tek-2465b.md) scopes, and the [HP 3488A](hp3488a.md) relay switch. **Claude adds it with you:** run `/mcp__beamfind__setup`, and have the adapter's IPv4 address and the instrument's GPIB address ready. Claude Code asks you before Beamfind connects to the adapter. Beamfind never searches the network. The entry then looks like this:

```toml
[units.dvm]
driver = "hp3456a"
address = "192.0.2.10"                # the adapter's own IPv4 address, not a name
link = "gpib0,1"                      # bus 0, and the address set on the instrument
gateway_serial = "0123456789ABCDEF"   # the adapter's serial number, third in its *IDN? reply
wiring_date = 2026-12-24

[units.dvm.wiring]
input = "supply CH1"
```

An HP 34401A's entry has `driver = "hp34401a"`, the address set on it in `link`, such as `gpib0,22`, and `volts`, `current` and `vm_comp` under `wiring`, unused ones too. It takes no `current_jack`, but needs `unconfirmed = true`: you accept that nobody has confirmed this driver. A Keithley 2000's is the same with `driver = "keithley2000"`, and `gpib0,16` from the factory. A [Fluke 8845A's or 8846A's, or a Tektronix DMM4040's or DMM4050's,](fluke-8846a.md#connect-it) has `driver = "fluke8846a"`, `gpib0,1` from the factory, and `current_jack` too. An HP 3457A's has `driver = "hp3457a"`, `gpib0,22` from the factory, `volts`, `current` and `vm_comp` under `wiring`, and `unconfirmed = true` too. An HP 3478A's has `driver = "hp3478a"`, `gpib0,23` from the factory, `volts`, `current` and `vm_comp` under `wiring`, and `unconfirmed = true` too. An older Keithley's looks like the one above, with `driver = "keithley197"` for a 197, 197A, 175 or 175A, or `"keithley195"` for a 195 or 195A, and `gpib0,20`, `gpib0,24` or `gpib0,16` if its address is still the factory's. A 175, 175A, 195 or 195A needs `unconfirmed = true` too. A generator's has `driver = "tek_afg"` or `"tek_afg3000"`, with [limits and wiring](#generator-wiring-and-limits) as over USB. An AFG2021's takes no `unconfirmed`, but nobody has tried it by GPIB yet, its turn-off included: a notice says so, and you stay near its panel. <!-- untested: afg2021-links -->

- **The adapter's serial number and the GPIB address say which instrument it is.** On each connection Beamfind asks the adapter, and goes on only if its serial number is `gateway_serial`. It takes your word for what sits at `link`. An instrument that can say who it is also gets asked once on each connection, and its make and model have to fit the driver. Its serial number isn't checked, so there's no `instrument_serial` here. If the answer doesn't fit or doesn't come, Beamfind doesn't ask that address again by itself, except to turn it off, which a due timer or a stop that goes on tries every 10 seconds. Check the address, then have Claude ask it with `bench_identify_network`.
- **Restart Beamfind after you give a GPIB address to another instrument.** One without outputs it asks only when it connects to the adapter, so it wouldn't notice. One that turns power on is asked in each call, and so is a relay switch.
- **Swap instruments only with every output off.** One that's pulled off the bus while it's on can only be turned off at its panel, and its timer's OFF goes to the one that took its place. Beamfind says so if it notices, which it can't between two of the same model that give no serial number.
- **A turn-off waits for its turn on the bus.** Usually that's no time at all. While a 2445B, 2455B, 2465B or 2467B makes one of its own measurements it's 3 to 11 seconds, and with `slow` up to a minute and a half. While a generator on that adapter loads a long waveform it's up to 30 seconds. **After 30 seconds the call ends and says that the output may still be on, and Beamfind goes on trying** until the output reads off. `bench_status` shows a notice as long as it does. Until then nothing on that supply or generator can be turned on or changed live, so the old stop never undoes something newer. A restart of Beamfind waits for it if something was on there, and otherwise ends it. If all that's too long for your circuit, put the instrument on an adapter of its own, and keep its power switch in reach.
- **A turn-on that has to wait more than 5 seconds for the bus is given up,** so that no power comes on late. Beamfind then says that the output may be on, and why. This relies on the adapter dropping what it couldn't send in time. We know that of one adapter only. If yours is another one, check the output after such a message.
- **The adapter has to answer `*IDN?` by itself,** as the device `inst0`, with four fields.
- **Give the adapter a fixed address,** in your router or on the adapter. If another device gets the address, Beamfind refuses it.
- **No USB field, line setting or `instrument_serial`** goes with these. Two entries can't have the same `address` and `link`.
- **Keep each instrument in the file once,** by USB, by its own port or here. Two entries would each have limits of their own. Setup notices one that's here twice if its serial number can show it, and otherwise often says which entry might be the same. By hand, look yourself.
- **Beamfind stays connected to the adapter** while it runs, but opens the instrument only for as long as a call takes, with the adapter's lock if it has one. In between, other programs can use the bus. If one of them has it when you call, the call says that it's in use and sends nothing: close the other program or wait, then call again. Only a turn-off goes on trying.

**You can also write it by hand,** for instance if the instrument can't be heard during setup, or the adapter gives no serial number but 0. Then check the file and restart, as in [Editing the file by hand](#editing-the-file-by-hand). If you don't know the adapter's serial number, write any word there: the refusal shows the whole reply.

## An instrument behind an AR488

An [AR488](https://github.com/Twilight-Logic/AR488) is a GPIB adapter that you build from an Arduino. It plugs into the lab machine by USB. We've tried it with an HP 3488A on one Arduino Uno without driver chips, with firmware 0.53.46. **Nobody has tried an HP 34401A behind one, or another board, yet.** <!-- untested: ar488-switch --> If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose). For now two instruments can be behind one: the [HP 3488A](hp3488a.md) and the [HP 34401A](meter.md#the-hp-34401a). `/mcp__beamfind__setup` adds it with you, and the entry looks like this:

```toml
[units.switch]
driver = "hp3488a"
usb_vid = "2341"                      # these two are the board's, from bench_scan
usb_pid = "0043"
usb_serial = "1234567"                # or usb_port = "1-2" for a board that has none
link = "gpib0,9"                      # always gpib0, and the address set on the instrument
wiring_date = 2026-12-30
```

- **Only this one instrument may be on the adapter,** and no other controller. Beamfind can't see what else is there, and a message could reach the wrong one.
- **It needs firmware 0.53.20 or later.** Older ones can lose characters, and Beamfind refuses them. It has to be set up as a controller, as it comes.
- **Beamfind restarts the board each time it opens the port,** if the board can be restarted that way. <!-- untested: ar488-restart --> That ends remote control for a moment and resets the bus. No device clear goes out, so a 3488A's relays stay as they are. Beamfind opens the port when it starts, and again after a fault.
- **Beamfind never has the adapter save a setting.** Once it's unplugged, it's as you left it.
- **A board with no USB serial number is known by its USB port.** Many copies with a CH340 chip have none. Then another board in that port would pass, but the instrument still has to say that it's the right model. If you gave the adapter a number of its own with `++id serial` and saved it, `gateway_serial = "000000042"` has Beamfind check that too, with all nine digits.
- **On a board without driver chips, take the GPIB plug off before the USB plug,** or switch the instrument off first. Otherwise the instrument feeds the board through its pins, which can harm it.
- **Keep other programs off its port.** ModemManager asks new ports whether they're a modem, and the adapter would pass that on to the instrument. `beamfind udev-rule --cable ttyACM0` keeps it away. Put that rule in before you connect the instrument.
- **If a message isn't taken within 3 seconds,** Beamfind says that it may not have arrived, and sends nothing again by itself.
- **No supply, generator or load yet,** since a turn-off could have to wait until the adapter is done reading.
- **No line setting, `address` or `instrument_serial`** goes with these.

## An instrument behind a UsbGpib

XyphroLabs' [UsbGpib](https://github.com/xyphro/UsbGpib) is a GPIB adapter the size of its plug, sold ready-made or as plans to build. **Nobody has tried Beamfind with a real one yet.** <!-- untested: usbgpib-instruments --> The source of its firmware has run with Beamfind on a computer, with a pretend instrument. If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose). For now three kinds of instrument can be behind one: the [HP 3488A](hp3488a.md), the [HP 34401A](meter.md#the-hp-34401a) and the TDS 540C, 754C and 784C scopes. `/mcp__beamfind__setup` adds it with you, and the entry looks like this:

```toml
[units.switch]
driver = "hp3488a"
usb_serial = "GPIB_09_0123456789ABCDEF0123"   # the adapter's, from bench_scan
link = "gpib0,9"                              # the same address as in usb_serial
wiring_date = 2026-12-30
```

**First switch its AutoID off, once.** With it on, as it comes, the adapter asks the instrument who it is at each power-on, and the answer becomes its USB serial number. Beamfind couldn't tell one from another then, so it refuses. The maker's program for Windows and their Python page for Linux do it, or these lines on the lab machine, as the user that Beamfind runs under. Take the right number from `/dev`:

```bash
python3 - /dev/usbtmc0 <<'EOF'
import fcntl, os, sys
adapter = os.open(sys.argv[1], os.O_RDWR)
fcntl.ioctl(adapter, 0x5B01)          # the next message is for the adapter itself
os.write(adapter, b"!autoid off\n")
EOF
```

Then switch the instrument off and on. Do this with nothing wired to an HP 3488A's relays: while AutoID is on, the adapter can also reset the instrument by itself, which opens them all.

- **It's only on USB while its instrument is on.** So an instrument that's off shows as an adapter that isn't there. <!-- untested: usbgpib-off -->
- **It needs firmware V2.5 or later.** Older ones can give an old reply for a new one.
- **Only this one instrument may be on the adapter.** A new address on the instrument changes the adapter's USB serial number, so then remove the entry and add it again.
- **If you move the adapter,** check that the entry still fits what it's plugged into. Another instrument of the same model at the same address looks just the same.
- **If a message isn't taken within 3 seconds,** Beamfind has the adapter drop it, so that it can't arrive later, and says that it may have arrived in part. <!-- untested: usbgpib-own-commands -->
- **No device clear goes out,** so a 3488A's relays stay as they are.
- **Close other programs that use the adapter.** Two at once would mix up each other's answers.
- **No supply, generator or load yet.**

## An HP 34401A on a serial cable

An HP 34401A can also be on [its RS-232 port](meter.md#its-rs-232-port), through a USB-serial cable. Its entry then names the cable in place of the adapter:

```toml
[units.meter]
driver = "hp34401a"
usb_port = "1-2"                # the USB port the cable is plugged in to
usb_vid = "0403"
usb_pid = "6001"
instrument_serial = "0"         # every 34401A gives 0
baud = 9600                     # these as in the meter's I/O MENU
data_bits = 7                   # 8 if its parity is none
parity = "even"
stop_bits = 2                   # always
flow_control = "none"
unconfirmed = true              # you accept that nobody has confirmed this driver
wiring_date = 2026-12-26

[units.meter.wiring]
volts = "supply CH1"
current = "nothing"
vm_comp = "nothing"
```

- **Which fields it gives says how Beamfind reaches it.** Never mix them with `address`, `link` or `gateway_serial`.
- **The cable is all that tells two of these meters apart.** If it has a USB serial number of its own, give that as `usb_serial` and leave `usb_port` out. The cable can then move to another USB port. With `usb_port` it has to stay in that one.
- **`stop_bits` is always 2.** The factory's setting is 9600 baud, even parity and 7 data bits (*34401A User's Guide*, 34401-90004, pp. 148, 163 and 164).

**For a [Keithley 2000](keithley-2000.md#on-a-serial-cable) on its RS-232 port** the entry is the same but for these: `driver = "keithley2000"`, the meter's own serial number as `instrument_serial`, always `data_bits = 8`, `parity = "none"` and `stop_bits = 1`, and the `baud` that SHIFT, RS232 shows at the meter, 4800 from the factory. <!-- untested: k2000-cable -->

## An HP E3631A

It has three outputs on one switch, so all three need limits and wiring. This one is on a [serial cable](hp-e3631a.md#connect-it):

```toml
[units.psu]
driver = "hp_e3631a"
usb_port = "1-2"                # the USB port the cable is plugged in to
usb_vid = "0403"
usb_pid = "6001"
instrument_serial = "HEWLETT-PACKARD/E3631A/2.1-5.0-1.0"   # its name, since it gives no serial number
baud = 9600                     # as under its I/O Config key
data_bits = 8                   # 7 if its parity is even or odd
parity = "none"
stop_bits = 2                   # always
flow_control = "none"
unconfirmed = true              # you accept that nobody has confirmed this driver
wiring_date = 2026-12-29

[units.psu.limits]
P6V = { volts = 5.5, amps = 1 }
P25V = { volts = 12.5, amps = 0.5 }
N25V = { volts = 12.5, amps = 0.5 }     # down to -12.5 V, given without the minus sign

[units.psu.wiring]
P6V = "the board's 5 V input"
P25V = "the board's +12 V input"
N25V = "the board's -12 V input"
```

Behind a [network adapter](#an-instrument-behind-a-network-adapter) it has the same limits and wiring, and these in place of the cable's fields:

```toml
[units.psu]
driver = "hp_e3631a"
address = "192.0.2.10"                # the adapter's own IPv4 address, not a name
link = "gpib0,5"                      # bus 0, and the address set on the supply
gateway_serial = "0123456789ABCDEF"   # the adapter's serial number, third in its *IDN? reply
unconfirmed = true                    # you accept that nobody has confirmed this driver
wiring_date = 2026-12-29
```

- **On a serial cable it always takes `usb_port`,** never `usb_serial`. The cable has to stay in that port.
- **Only one with that name can be in the file on a serial cable.** The name ends with the firmware, so take it from `bench_identify_port`. Behind an adapter you can have more than one.
- **It takes no `supply_volts_cap` or `supply_amps_cap`,** since it has no shutoffs.

## Optional limits and voltage caps

This section is about the Keithley.

**With `"none"`, only the channel rating bounds that quantity in the bench file.** In the supply example at the top of this page, CH2 has no volts or amps limit below 30 V and 1.5 A. `bench_status` and `supply_status` warn which limits are missing and give the ratings. The output-on preview warns too if that channel would go live. A warning alone doesn't block a turn-on.

On CH1, Beamfind enforces 5.5 V and 0.5 A in software. On CH3 it also manages the supply's own voltage cap because `supply_volts_cap = true`. The flag takes a boolean and defaults to `false`. Requesting a cap requires a numeric voltage. The Keithley has no corresponding current cap and rejects `supply_amps_cap`.

Check `supply_status` for the actual cap value (`vlimit`) and whether it's active (`vlimit_on`). An active cap the file doesn't request appears as `found, not managed by Beamfind`. Beamfind leaves it alone and respects it when checking voltage, even with `volts = "none"`.

## Changing the bench with Claude

Ask Claude to compare `bench_status` with `bench_file_read`. The first shows the running bench. The second shows the file as Beamfind last loaded or wrote it, any edits waiting for a restart and whether the file changed on disk.

- **Limits** change live through the [limits tools](#changing-limits-through-beamfind). Finish any pending restart first.
- **Wiring and a meter's current jack** change through `bench_wiring`. Tell Claude what goes where now. It doesn't ask you for approval, the note counts at once, and approvals for that instrument end, so your next prompt quotes the new one. **A relay switch's parts, wiring date, serial line settings, setup version and default output timer** change through `bench_file_edit`. Check the old and new values in the prompt. Beamfind saves the previous file in `bench-history/` either way.
- **To remove an instrument**, check that `before` matches its entire entry in `bench_file_read`. Turn off and verify its switchable outputs first. Until the restart, you can still read the instrument and switch those outputs off. Removal reads the outputs once more. **If Beamfind can't read them,** because the instrument is sold, broken or switched off, it can go all the same. The prompt then shows what Beamfind last knew of each output, such as that CH1 was on. If you still have the instrument, look at it first: after the restart Beamfind can't turn it off. An output that reads on has to be turned off first. If you took its panel back, approve `bench_reclaim` first. A meter has no outputs. Removing it neither turns it off nor checks it. Its function and the circuit stay as they were. To change the USB serial, cable IDs or driver, or the serial of an instrument that Beamfind has identified, remove the instrument and add it again. Beamfind may have to restart in between, and says so.
- **To add a USB instrument**, plug it in and switch it on first. Beamfind checks the new entry against the instrument's own `*IDN?` reply, with the check that every connection makes, and refuses it if they differ. If the instrument hasn't answered since it was plugged in, the approved add asks it once, as `bench_identify` does. For an AFG2021 that also reads and empties its error list, and the result gives the errors. An instrument that gave no full answer can't be added until its USB cable has been unplugged and plugged in again. If it hasn't answered and setup can't ask through its driver, the entry is written unchecked, and the result says so.
- **To add a meter, a load, or a Korad, OWON or E3631A supply on a serial cable,** or move a load to another USB port, switch it on and approve `bench_identify_port` first. The edit never opens a serial port. It needs the answer that the instrument gave on that cable since it was plugged in, through the same driver and line settings, and refuses an entry that differs. A later try with no answer takes the earlier one away. If the edit is refused, it gives the call to make. A driver of your own that declares no identity sequence is written unchecked, and the result says so.
- **To add an instrument on its own network port or behind an adapter,** or change its `address` or `link`, approve `bench_identify_network` first. The edit itself opens no connection. It needs what that call heard there since Beamfind started, and refuses an entry with another serial number, the instrument's or its adapter's.
- **To correct an instrument serial that was wrong from the start**, approve a `bench_file_edit` with the old and new `instrument_serial`. The prompt shows both. Beamfind goes ahead only if its records show that it never controlled the instrument, and otherwise says what speaks against that. The edit doesn't read the outputs, so they could be on. Look at the instrument. If Beamfind refuses, remove the instrument and add it again.

Each `bench_file_edit` call needs its own approval. Apply edits with `bench_restart` once Beamfind has nothing of its own under way: [what a restart waits for](install.md#updating). An output that you turned on stays as it is. Or approve the last edit with `restart: true`: once it's saved, Beamfind makes the same checks and restarts by itself, which applies every waiting edit and briefly disconnects every session. If something is in the way, the edit stays saved, nothing restarts, and the result says what to finish before `bench_restart`. Claude can release its own reservations with `bench_release`. Check the result and refresh the tools as in [setup](install.md#5-set-up-the-bench-with-claude). If the file changed by hand, Claude should report that to you and leave the restart to you.

## Changing limits through Beamfind

**Generator.** Use `afg_limits_lower` to reduce `high` or increase `low`. Give just the changed bounds. Unless CH1 reads off, its peaks must fit the new range. Widening the range or changing the load counts as a raise. CH1 must read off for a load change. Tightening the limits or changing the load ends grants covering this generator.

If you change the load and tighten either endpoint, split this mixed change into two calls. Use `afg_limits_lower` for the tighter bounds and `afg_limits_raise` for the load, in either order. Choose an order that keeps the intermediate limits valid. For the raise alone, give `afg_status` the proposed `after` table. Copy its `change` line into `afg_limits_raise` with complete, current `before` and proposed `after` tables. Every raise prompts.

**Supply.** Start with the channel's `limits` in `bench_status` or `supply_status`. The tools keep file comments and save the previous file in `bench-history/` in the state directory. Split changes that tighten one field and loosen another into two calls.

**Load.** Use `load_limits_lower` for the fields to tighten, for example `load_limits_lower(limits={"INPUT": {"amps": 1}})`. It needs no approval. The input must read off, or read on with each shutoff setting already inside its new limit, where that has a number. Use `load_limits_raise` to increase a number or change it to `"none"`. Give `load_status` the proposed `after` table and copy its `change` line, with complete `before` and `after` tables. Every raise prompts. A limit with a number is the load's own shutoff too. So once the input reads off, a shutoff that's above a new limit goes down to it, and one that stands at the old limit goes up with it, with `"none"` to the model's rating. What you set at the panel to something else stays.

The rest of this section is about the Keithley. For a Rigol, see [its page](rigol-dp800.md#limits).

**Lower without a safety prompt.** Give `supply_limits_lower` just the fields to change. Reduce a number, replace `"none"` with a number or request a voltage cap. For example, with CH1 set to 5 V and 0.2 A or less, you can tighten the example's limits and request a cap in one call.

```text
supply_limits_lower(limits={"CH1": {"volts": 5.0, "amps": 0.2, "supply_volts_cap": true}})
```

Beamfind checks the output state and both setpoints when you change volts, amps or the cap on a physical channel. Changes to combined rows or `high_voltage_v` alone write nothing to the supply. If a setpoint is too high, turn the channel off and lower the setpoint with `supply_configure` first. On an off channel, Beamfind tries to install the requested cap as part of the lower. On a live channel whose setpoints fit, the software limits can take effect immediately. Once the channel reads off, connection setup or a later output-on can install the cap. Check the result's notices and verify the cap in `supply_status`. A call can fail after the file has changed, so check the limits too if you get an error.

**Raise only with your approval.** Use `supply_limits_raise` to increase a number, change it to `"none"` or drop a managed cap. Claude Code asks every time, even with an arming grant. Compare the complete `before` and `after` values for all rows, including `volts`, `amps`, `high_voltage_v` and, for physical channels, `supply_volts_cap`. The old values must match the limits in force. To change `volts` to `"none"` on a managed channel, include `supply_volts_cap` set to `false` in `after`.

A raise writes nothing to a live channel's cap. On an off channel it may raise or remove a managed cap only if the active cap is at or above the old voltage limit, whoever set it. Beamfind keeps and reports a tighter one. For example, if the old limit is 5 V, a 5 V cap can move up with an approved raise, but a 4 V cap stays.

**While CH1 and CH2 are paired**, a lower or raise that changes a physical channel's volts, amps or cap leaves the member caps alone. Check `bench_status` for each managed member's pending target and the reason it has to wait. Beamfind can verify the member caps only once the mode reads `NONE` (independent).

**Clearing a cap the bench file doesn't ask for.** Check the load, turn the channel off and verify it. If the file no longer requests the cap, you can clear it at the panel under **Max Volt Set**. Or use `supply_limits_lower` to set the voltage limit to the existing cap's value and `supply_volts_cap` to `true`, then approve `supply_limits_raise` with `supply_volts_cap` set to `false`. Use this route only when the first step doesn't raise the voltage limit and the setpoints fit.

## Editing the file by hand

You can still edit the file yourself. Avoid saving while a limits tool or `bench_file_edit` is writing. A save in the instant between the final file check and replacement can be lost. If the file's contents (even a comment) or resolved path differ from what Beamfind loaded or last wrote, it refuses tool edits. The running service keeps its current limits. Claude should report the conflict to you. Handle any edits and the restart yourself, even when a tool error gives the commands. Run `beamfindd --check` to check the file, drivers and catalogs. It opens no instrument and writes nothing, but it runs the Python code of every driver in your `instruments` folder, so review a new driver first. Review the tool count and warnings about limits set to `"none"` even if the check succeeds. Then run `beamfind restart` when the bench is idle.

At start-up Beamfind compares the loaded limits with its record in `limits-written.json` in the state directory. The first run establishes a baseline. For a looser field, including a dropped cap request, look for a **raised by hand** notice with the old and new values in `bench_status`. It stays until Beamfind next changes that instrument's limits. Raising a number or deleting a cap request by hand doesn't loosen an active cap on the supply.
