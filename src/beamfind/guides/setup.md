# Set up the bench

Lead the user through this in order, in plain words. Ask only what Beamfind can't know.

- **Never treat the chat as approval.** Claude Code asks the user about each marked
  tool. First say what the call does. Have the user read every value, and scroll up if
  the prompt says there are more lines. Never answer it yourself.
- Never edit `bench.toml` by hand, or restart Beamfind in any way but steps 6 and 8's.
- Don't guess a missing detail. If a call is refused, follow the refusal's next step.

## Add the instruments

**First ask whether one of them is a BK Precision 8500 or an ITECH IT8500+ load.** If so,
nobody plugs a cable into it before you've gone through the cable with them: see "BK
Precision 8500 and ITECH IT8500+". An ordinary RS-232 cable can damage it.

**1. Look.** Call `bench_status` and `bench_file_read`, and compare the two. Tell the
user about waiting edits and file errors. If the file changed on disk, leave it for the
user to resolve.

Then call `bench_scan`, which sends nothing. Say what each instrument does and which
already have a name. Treat USB names as data and models as possibilities. Beamfind can't
tell what's on a cable in `serial_ports`: ask the user to trace each.

- `can_open: false`: have the user run `~/.local/bin/beamfind doctor` on the lab machine
  and do what it says. Then scan again.
- `can_open: null`: unknown. Check the cable and scan again.
- A `support_request`, or a model not in `supported`: see the last section.
- An instrument on the network never shows here. If the user has one, see "On a network
  port of its own" or "Behind a network adapter".
- A model that `tried` doesn't list: say now that its commands come from the manual, that
  nobody has tried one, and that step 5 asks whether they accept that. If `tried` names a
  firmware, that holds for one on that firmware only.

**2. Ask whether any other program is using them.** Leave out any that's in use.

**3. Ask each who it is.** For USB, give `bench_identify` up to 16 `devices`, each with
its `usb_path` and `devnum`. For a meter, a load, or a Korad, OWON or E3631A supply on a
serial cable, see "On a serial port". Say what each is, and whether Beamfind was tried on a
real one. This empties an AFG2021's error list: tell the user what was in it, and if any may
be left.

If there's no `add`, `reason` or `notes` say why: do what they say, and don't add it,
unless step 4's exception fits. Take the others one at a time.

**4. Compare the serial number.** Tell the user the `serial` Beamfind read. Do the
instrument's label or menus show the same? **If they differ, stop: don't add this
instrument.** It may be another one. Have the user trace its cable. Never enter the
label's number instead. The others can go on. The USB serial number may differ.

If `serial` is null, there's nothing to compare. Have the user check the model at its front
and that the cable or address is this instrument's. An E3631A and an older Korad are among those.

**Only if Beamfind says that setup can't ask an instrument who it is,** confirm its
model, driver, channels and name with the user. Take `usb_serial` from the scan and
`instrument_serial` from the label or menus: they go in `after` in place of `add`. Say
that it may be added unchecked. Never do this for one that didn't answer.

**5. Ask about wiring and limits.** Ask what's connected to each of its `channels`,
unused ones too, and whatever else its section below asks. Put the user's words in
`wiring`. `wiring_date` is the day they checked it: today, if they just did. Suggest the
limits that section asks for, within what the ratings, wiring and load can safely take.
Offer `suggested_name`.

**If `add_also_needs` lists `unconfirmed`,** nobody has confirmed the commands on this
model and firmware. **That includes the turn-off, so they keep the panel in reach.** Say
so, with what its note says, and ask whether they accept that, for a later firmware too
as long as nobody has confirmed it. Only on a clear yes, give it as true. Never give it
for them.

**6. Add it.** Before the last add, offer a restart with it. It applies every waiting
edit and briefly disconnects every session: say so, and give a load's panel warning. On
a yes, `bench_release` what this session holds and set `restart` to true, in that edit
only.

Then call `bench_file_edit` with the name in `instrument`, a short `reason`, and in
`after` everything from `add` plus what `add_also_needs` lists. Beamfind checks the entry
against the answer from step 3, and asks only a USB instrument that hasn't given one. So keep
it plugged in and on: the restart connects to it anew, and step 9 shows whether it answers.

**7. Right after the first add, offer to allow the stop tools.** Otherwise Claude Code
may ask before a turn-off. They come first in `allow_rules`: `bench_safe`, then the
instrument's own off tool if it has one. Show just those, and where they go:
`~/.claude/settings.json` where Claude Code runs, beside any rules already there. For a
supply:

```json
{"permissions": {"allow": ["mcp__beamfind__bench_safe", "mcp__beamfind__supply_output_off"]}}
```

Change the user's settings only after a clear yes. Never offer a rule for a marked tool.
Offer each later instrument's off tool when it's added.

**8. Restart and reconnect.** If the last add says `restarting: false`, it's saved:
don't send it again. Explain `reasons`, wait, and follow `next`. If no edit asked for a
restart, give step 6's warnings, release what this session holds, and call
`bench_restart` when the bench is idle. If it's refused, explain why and wait.

This session's own approval from `bench_arm` keeps the bench busy too, even if the
session holds nothing. Once the whole test is over, end it: call `bench_release` with
`end_approval` set to true, and name any instrument. During a test, tell the user before
you give it up.

Tell the user about any `unreached` instrument: its outputs may be on. Check
`bench_status`. In each session, the user types `/mcp`, picks `beamfind` and chooses
**Reconnect** to see new tools.

**9. Check each instrument, and show how to stop it.** Call its status tool, such as
`supply_status`, and ask whether its display agrees. A meter's status takes no new
reading, so compare its function. Then say how to stop it, at its panel or by asking
you.

**If they disagree, believe the display, call `bench_safe` and turn nothing on.** Only
if the display still shows it on, have the user stop it by its section's panel steps:
those keys toggle, so on an output that's off they turn it on.

**10. Offer the rest of each one's `allow_rules`.** First say what they can do without a
prompt. Their names start with the instrument's.

- `afg_configure` and `afg_trigger` can change a live generator, and `load_configure` a
  live load's setting, within what the user approved.
- `meter_measure`, and `meter_configure` on a DMM4020, 8808A or Fluke 45, can pass current in
  resistance, continuity and diode tests. A change into, within or out of current can open
  the circuit in a meter's current jack, for a moment or for good.
- A relay switch's tools move its relays, whatever is wired to them.

**11. Pass on the bench test that an add's notes offer.** Do it once. On a no, don't ask
again. On a yes, it comes after step 12: the notes give the command to type.

**12. Finish with a fresh start.** Before the first real work, have the user type
`/clear`, or start a new session, in every session that was open. Only then does Claude
get Beamfind's notes on the new instruments. Reconnect brings just their tools.

## Supply

Go by the supply's `driver`, and use only its part. Each make is stopped at the panel in
its own way. If the user has several, say which steps are for which.

### Keithley 2220 and 2230 (`keithley2230`)

- Give `volts` and `amps` for every channel and for both combined outputs, `V1+V2` and
  `I1+I2`. `"none"` allows that value's rated maximum.
- For a board, suggest a little over its voltage, such as 3.6 V for 3.3 V or 5.5 V for
  5 V, and a little over the current it draws. If that's unknown, start low and raise it
  later.
- For an unused channel suggest 0 V and 0.1 A, and for both combined outputs 0 V and
  0 A. Until they're raised, Claude can't set a positive voltage there or use the
  combined modes. **They can still be turned on at 0 V.** Limits don't bind the panel.
- Suggest `supply_volts_cap` only if the user wants the supply itself to enforce a
  channel's voltage limit. It needs a number in `volts`. It restricts the front panel
  too, and can lower the voltage set on a channel that's off.
- Tell the user that an output stays on until it's turned off, unless they ask for a time.
  Give `timer_default_s` only if they want a timer at every turn-on.
- **Stopping it at the panel:** if unsure, use the power switch. Otherwise press Menu if
  the display shows REM. Then press Output once, only if a channel shows readings and
  not OFF. It toggles: with the outputs off, it turns them on (Keithley *Series 2200*
  user manual, pp. 7 and 16).
- **Have the user turn Output Recall off** (Menu > User Settings). With it on, outputs
  can come back on at power-up (p. 20).

### Rigol DP800 (`rigol_dp800`)

UG is Rigol's *DP800 User's Guide*, UGH04109-1110. PG is its *DP800 Programming Guide*,
PGH03109-1110.

- **Say first that this driver is written from Rigol's manuals, and that nobody has tried
  it on a real supply.** Step 5's `unconfirmed` question is about that.
- **Propose USB, even if it's on the network.** Owners report that its network port hangs,
  at times with the panel. Then only the power switch turns an output off. If the user
  wants the network all the same, say that first. They should stay near that switch, and
  keep mDNS (iPhones, avahi-daemon, on the lab machine too) off that network. Its address
  is under Utility > I/O Config > LAN (UG p. 2-52). Without an A it needs an option.
- **Never connect a battery, a charged capacitor bank or another supply to an output.**
  This supply can't take power in (UG p. III). Ask before going on.
- **Have the user see at the panel that these are off.** Beamfind sets nothing and turns
  nothing on while it finds one of the first two on. The third blocks CH1 and CH2. If the
  keys do nothing, step 3 left the supply in remote: press **Back** first.
  - Each output's timer and delayer: select the output, but not with its On/Off key. Then
    press **Timer**, which opens their page. The menu there switches each (UG p. 2-15).
  - The trigger inputs, if the supply has that option: **Enable** has to be off for each
    of D0 to D3 (UG pp. 2-38 and 2-39).
  - On a DP832, **Track** has to say Off for CH1 and for CH2, and Utility > System >
    Track Set > On/Off has to say Disable (UG pp. 2-11 and 2-12).
- Give `volts` and `amps` for each output it has: CH1, CH2 and CH3 on a DP832, CH1 and
  CH2 on a DP821 or DP822. There are no combined outputs. `"none"` allows the output's
  rating. For a board, suggest a little over its voltage and the current it draws. Never go
  above the rating: 30 V, 3 A on CH1 and CH2 and 5 V, 3 A on CH3 of a DP832, 60 V, 1 A on CH1
  and 8 V, 10 A on CH2 of a DP821, and 20 V, 5 A on CH1 and 5 V, 16 A on CH2 of a DP822. For an
  unused output suggest 0 V and 0.1 A, with neither of the shutoffs below. Limits don't
  bind the panel.
- **Ask whether the supply itself should also shut an output off at its limits,** with
  `supply_volts_cap` and `supply_amps_cap`. Put it to them like this, figures included:

  > Beamfind can set the supply's own shutoffs to your limits each time it turns an
  > output on. It never loosens one that's tighter. They aren't exact: one can act 0.5%
  > and 0.5 V, or 0.5% and 0.5 A, below or above its level. So an over-current shutoff
  > under about 0.5 A tells little, though the current you set still limits the output.
  > And with a volts limit close to the voltage you use, the output can shut off at once.

  Those figures are Rigol's (UG p. 5-3). For a DP822 say that there are none. Each needs
  a number as its limit.
- **Our own advice, not Rigol's:** with those shutoffs, suggest a volts limit about 1 V
  above the working voltage, and an amps limit about 0.6 A above what the load draws.
- Ask if any outputs are wired together, in series or in parallel. On a DP832 Rigol allows
  only CH1 with CH2 or with CH3, never CH2 with CH3 (UG p. 2-8). **Beamfind doesn't know
  about it, and switches them one after the other.** Say it in `wiring` for each of them,
  and choose limits whose sum is safe.
- **Beamfind runs its timer.** Tell the user the generator's conditions and have them make
  its check here too. A turn-on has a timer only if they ask for a time. Give
  `timer_default_s` only if they want one every time.
- **Stopping it at the panel:** if unsure, use the power switch. The same if it's on its
  network port and seems to hang, or its screen and Beamfind disagree. Otherwise press the
  On/Off key beside each output that's on, and only those. It toggles: on an output that's
  off, it turns it on. If a key does nothing, somebody may have locked it (UG p. 2-70): use
  the power switch. Don't use the key for all outputs: it can turn them all on (UG
  p. 1-5).

### HP and Agilent 66xx (`hp66xx`)

It's behind a GPIB adapter: see "Behind a network adapter" for asking it. UB is the user's
guide 5962-8196, UC 5962-8194 and P the programming guide 5962-8198.

- **Say first that this driver is written from the makers' guides, and that nobody has tried
  it on a real supply.** Step 5's `unconfirmed` question is about that.
- **If it doesn't answer, it may speak the older command language.** Many 6631B to 6634B were
  delivered so. Have the user press **Address** and look at `LANG`, which has to say `SCPI`
  (UB pp. 19, 37). A supply in the other language wakes up with its output on, at 0 V (P
  p. 83), so check that nothing is connected.
- **Ask whether a battery will ever be on it.** If so, leave `supply_volts_cap` out: the
  supply's over-voltage shutoff shorts what's connected when it trips (UB p. 26), and can
  act 2.4% and up to 1.2 V early. With option 760 Beamfind never sets it anyway.
- It has one output, `CH1`. Give `volts` and `amps`. `supply_amps_cap` isn't possible, since
  the over-current shutoff has no level of its own.
- **Beamfind runs its timer,** and the way there is an adapter's bus. Tell the user that a
  turn-off waits while another instrument on that bus measures, and that the output stays on
  if the computer, the network or the adapter fails.
- **Stopping it at the panel:** if unsure, use the power switch. Otherwise, and only if the
  display doesn't show **Dis**, press **Local**, then **Output On/Off** once. It toggles (UB
  pp. 36, 38).

### HP E3631A (`hp_e3631a`)

By HP, Agilent or Keysight, on a USB-serial cable or a GPIB adapter: ask the user which. The pages
are those of its User's Guide, E3631-90002. It has three outputs, `P6V`, `P25V` and `N25V`.

- **Say first that this driver is written from the maker's guide, and that nobody has tried it on
  a real supply,** its turn-off included. Step 5's `unconfirmed` question is about that.
- **Before you ask it who it is, have the user take everything off its outputs, then switch it off
  and on once.** Another program may have left a trigger waiting, which can change an output up to
  an hour later (p. 101), and nothing shows that. By the guide, switching the supply off clears it
  (p. 99). Say that this also sets all three to 0 V.
- **The link is chosen at the panel,** under I/O Config, and only one works at a time (p. 66).
  - RS-232: see "On a serial port". The cable has to be a null modem that crosses DTR and DSR too
    (pp. 72 to 75). With three wires the supply hears and never answers. Give `baud` as its menu
    shows it, 9600 from the factory (p. 67). `data_bits` is 8 with parity `none`, or 7 with `even` or
    `odd`. `stop_bits` is always 2 and `flow_control` `none`. Beamfind doesn't take 300 or 600 baud:
    have the user set 9600.
  - GPIB: see "Behind a network adapter".
- **On a serial cable, ask whether that cable is for this supply alone.** A stop sends its OFF before
  it asks who's there, so anything else on it would get that. If it isn't, don't add it.
- **There it's known by its USB port:** `usb_port`, never `usb_serial`. The cable stays in that port.
  It gives no serial number, so `instrument_serial` is its name, as `add` has it, and only one with
  that name can be in the bench file. Behind an adapter there can be more than one.
- **One switch turns all three on and off.** So ask what's on each, unused ones too, and give `volts`
  and `amps` for all three: up to 6 V and 5 A for `P6V`, and 25 V and 1 A for the others. For an unused
  one suggest 0 V and 0.1 A. It still has to be named in each turn-on, and any stop turns all three off.
- **`N25V` is negative, and its volts are given without the minus:** 12 means -12 V. Say so when the
  user reads its limits.
- **Never a battery, a charged capacitor or another supply on an output.** Off doesn't disconnect
  anything (p. 96), and current from outside can damage the supply (p. 179). Ask before going on.
- `supply_volts_cap` and `supply_amps_cap` aren't possible, since it has no shutoffs. Only the
  current limit protects the circuit.
- **Beamfind runs its timer.** The outputs stay on if the computer, the service or the link fails.
  Behind an adapter, a turn-off waits while another instrument on that bus is in use.
- **Stopping it at the panel:** if unsure, use the power switch. Otherwise, and only if the display
  doesn't show **OFF**, press **Local**, then **Output On/Off** once. It toggles (pp. 13, 15, 60).
- Its keys stay locked until the user presses Local. `guide/hp-e3631a.md` has the rest.

### Korad KA3005P and its kin (`korad_ka`)

A Korad KA3003P, KA3005P or KA6003P, an RND 320-KA3005P, or a Tenma 72-2535, 72-2540 or
72-2550, on its USB port or by RS-232. See "On a serial port" for asking it: 9600 baud, 8 data
bits, no parity, 1 stop bit, no flow control.

- **Say first that we haven't tested this driver on a real supply, and that nobody has compared
  its "off" with a meter yet.** After a turn-off, the user looks at its OUT light or a meter.
- **Ask whether that cable is for this supply alone.** A stop sends its OFF before it asks who's
  there, so anything else on it would get that. If it isn't, don't add it.
- **It's known by its USB port:** `usb_port`, never `usb_serial`, since two of these supplies can
  have the same number there. The cable stays in that port.
- **An older one gives no serial number.** `instrument_serial` is then its name, such as
  `KORAD/KA3005P/V2.0`, and only one with that name can be in the bench file.
- It has one output, `CH1`. Give `volts` and `amps`. `supply_volts_cap` and `supply_amps_cap`
  aren't possible, since there's no command for the levels.
- **Beamfind runs its timer.** The output stays on if the computer, the service or the cable
  fails.
- **Stopping it at the panel:** its power button, which always works. Its other keys can be
  locked while Beamfind uses it.

### OWON SPE (`owon_spe`)

An OWON SPE3051, SPE3102, SPE3103, SPE6053, SPE6102 or SPE6103, or a Kiprim DC310S, on its USB
cable. See "On a serial port" for asking it: 115200 baud, 8 data bits, no parity, 1 stop bit, no
flow control. The scan shows only a USB-serial chip, `1a86:7523`, which many things have, so ask the user which it is. One
with a LAN port in its place can't be used. UM is OWON's *SPE Series User Manual*, V1.0.6.
The DC310S has the same keys.

- **Say first that we haven't tested this driver on a real supply, and that nobody has compared
  its "off" with a meter yet.** After a turn-off, the user looks at the light of its On/Off key or
  a meter.
- **Have the user switch off two things at the panel,** which Beamfind can't read. If the output
  comes on by itself at power-on, they hold **On/Off** for 3 seconds (UM p. 14). If the display
  shows **List** at the top, they hold **Memory** for 3 seconds: the next "on" would run a list with
  volts and amps of its own (UM pp. 13, 14).
- `usb_port`, never `usb_serial`, since its USB chip gives no number.
- It has one output, `CH1`. Give `volts` and `amps`, up to 30 V for an SPE3 or a DC310S and 60 V for an SPE6,
  and 5 A for an SPE3051 or SPE6053 and 10 A for the others.
- **Propose `supply_volts_cap` and `supply_amps_cap`.** Its two shutoffs are always on, from the
  factory above what it can give. With these, a turn-on sets them to the limits.
- **Ask what's on its front USB port.** It only charges, and Beamfind can't switch it off.
- **Beamfind runs its timer.** The output stays on if the computer, the service or the cable
  fails.
- **Stopping it at the panel:** if unsure, use the power button. Otherwise press On/Off, and only
  if it's lit. It toggles.

### Siglent SPD3303X and SPD3303X-E (`siglent_spd`)

Over USB alone, not by its network port. QS is Siglent's quick start, EN_02A.

- **Say first that we haven't tested this driver on a real supply, and that nobody has compared
  its "off" with a meter yet.** After a turn-off, the user looks at the lights of its output keys
  or a meter.
- Give `volts` and `amps` for `CH1` and `CH2`, up to 32 V and 3.2 A. `supply_volts_cap` and
  `supply_amps_cap` aren't possible.
- **Ask what's on CH3 too, and put it in `wiring`.** Beamfind can't read CH3 and never turns it
  on. A stop of the whole supply sends it an OFF, but can't tell whether that worked, also when
  `bench_safe` says `all_off`. So the user looks at its key.
- **Ask whether a battery will ever be on it.** One with about the volts its output is set to, or
  more, keeps that from reading off. Once the output's timer has run out, Beamfind sends all three
  outputs an OFF every 10 seconds, until the battery is off.
- **Have the user see that Ser, Para and the supply's own timers are off.** With one of them on,
  Beamfind sets nothing and turns nothing on.
- **Beamfind runs its timer.** An output stays on if the computer, the service or the cable fails.
- **Stopping it at the panel:** if unsure, or if a lock shows on the screen, use the power switch.
  Otherwise press the On/Off key below the number of each output whose light is on, and only
  those. It toggles. Don't use All On/Off: it can turn everything on (QS p. 5).

### Siglent SPD1305X and SPD1168X (`siglent_spd1000x`)

Over USB alone, not by its network port. UM is Siglent's *SPD1000X User Manual*, E03B.

- **Say first that we haven't tested this driver on a real supply, and that nobody has compared
  its "off" with a meter yet.** After a turn-off, the user looks at the light of its On/Off key
  or a meter.
- Give `volts` and `amps` for `CH1`, up to 30 V and 5 A on an SPD1305X and 16 V and 8 A on an
  SPD1168X. `supply_volts_cap` and `supply_amps_cap` aren't possible.
- **Ask whether its Vsense key is lit.** That's 4-wire sense. Then its sense leads have to be at the
  load before each turn-on, or the output can go up to 1 V too high (UM p. 38).
- **Ask whether a battery will ever be on it.** One with about the volts its output is set to, or
  more, keeps that from reading off. Once the timer has run out, Beamfind sends it an OFF every 10
  seconds, until the battery is off.
- **Have the user see that the supply's own timer is off.** With it on, Beamfind sets nothing and
  turns nothing on.
- **Beamfind runs its timer.** The output stays on if the computer, the service or the cable fails.
- **Stopping it at the panel:** if unsure, or if a lock shows on the screen, use the power switch.
  Otherwise press On/Off briefly, and only if it's lit. It toggles, and held for a second it
  switches the supply's own timer (UM p. 23).

## Generator

The first points are a Tektronix's. A Siglent SDG and a Rigol DG have two channels and no
Trigger Out: use their own parts below, with what's said here about `load`, the limits, their
preview and the timer.

- Have the user trace both outputs, `CH1` and `TRIGGER_OUT`. **Trigger Out can drive 0
  to 3.5 V even with CH1 off.** Connect it only to an input that can take 3.5 V.
  For an AFG3021B, one that can take 5 V: its manuals say TTL and give no highest voltage.
- Use `load="high_z"` unless the user confirms a 50 Ω termination at the receiving end.
  Then use `load=50`. **Declaring 50 Ω with a high-impedance input doubles the actual
  voltage relative to the display.**
- Ask for the highest and lowest safe voltages at that load, for `high` and `low`. Each
  `"none"` allows that end of the full range: ±10 V at High Z or ±5 V at 50 Ω (Tektronix
  *AFG2021 Quick Start User Manual*, 071-2926-00, pp. 21 and 59).
- **Preview the limits before the add** with `bench_file_read`. This gives
  `CH1 −1 V to +1 V at High Z`:

  ```json
  {"proposed":{"driver":"tek_afg","limits":{"CH1":{"high":1,"low":-1,"load":"high_z"}}}}
  ```

  Check the `shown` lines with the user. Copy them exactly into `shown` in
  `bench_file_edit`, with the same driver and limits in `after`. If either changes,
  preview again.
- **Beamfind runs its timer.** A turn-on has one only if the user asks for a time. Give
  `timer_default_s` only if they want one every time. It can turn CH1
  off only while the service runs, the computer is awake and the link to it is up. Have
  the user check with `~/.local/bin/beamfind doctor` on the lab machine that the service
  keeps running after they log out (lingering).
- **Stopping it at the panel:** if unsure, use the power switch, which stops both
  outputs. Otherwise press Cancel twice if the panel is locked, then Channel On/Off only
  if CH1 shows on. It toggles (same manual, pp. 23 and 33). Trigger Out stays live.

### Siglent SDG2000X and SDG1000X (`siglent_sdg`)

An SDG2042X, SDG2082X, SDG2122X, SDG1032X or SDG1062X. UM is Siglent's *SDG2000X User Manual*,
UM0202X-E02C.

- **Say first that we haven't tested this driver on a real generator yet,** its turn-off
  included. Step 5's `unconfirmed` question is about that.
- **Propose its network port.** See "On a network port of its own". Owners have had trouble with
  its USB port on Linux: late answers, and a port that got stuck.
- Give `high`, `low` and `load` for `CH1` and for `CH2`. For an unused channel suggest 0.5 V and
  −0.5 V at `high_z`.
- `wiring` needs `CH1` and `CH2`, and asks for two sockets on the back: `AUX_OUT`, which is Aux
  In/Out, and `CLOCK_OUT`, which is 10 MHz In/Out. **Both can be live with the outputs off,** and
  Beamfind doesn't switch them. Connect them only to inputs that can take 5 V.
- **Have the user switch these off,** or Beamfind sets nothing: tracking and coupling under
  Utility > CH Copy Coupling, and Wave Combine under Utility > Output Setup (UM pp. 109 to 113).
- **Stopping it at the panel:** if unsure, use the power switch. Otherwise press a channel's
  Output key once, briefly, and only if it's lit. It toggles. Held for two seconds, it changes the
  load setting (UM p. 14).
- `guide/siglent-sdg.md` has the rest.

### Rigol DG1000Z (`rigol_dg1000z`)

A DG1022Z, DG1032Z or DG1062Z. UG is Rigol's *DG1000Z User's Guide*, UGB09109-1110.

- **Say first that we haven't tested this driver on a real generator yet,** its turn-off
  included. Step 5's `unconfirmed` question is about that.
- Its network port or USB: let the user choose. See "On a network port of its own".
- Give `high`, `low` and `load` for `CH1` and for `CH2`. `load` is `high_z` or whole ohms. For an
  unused channel suggest 0.5 V and −0.5 V at `high_z`.
- `wiring` needs `CH1` and `CH2`, and asks for three sockets on the back: `SYNC1` and `SYNC2`, each
  channel's Sync/Ext Mod/Trig/FSK, and `CLOCK_OUT`, which is 10MHz In/Out. **All three can be live
  with the outputs off,** and Beamfind doesn't switch them. Connect them only to inputs that can
  take 5 V.
- **Ask whether a PA1011 amplifier is connected.** Beamfind can't see one. It makes up to ten times
  the levels, up to about 12 V, and with an offset of its own it can give 12 V while both outputs
  are off (UG pp. 2-109 and 2-111). So have it in `wiring`, choose limits that fit it, and tell the
  user to switch it off by itself.
- **Have the user check these.** Tracking and coupling are off under Utility > Coupling Set, or
  Beamfind sets nothing. For each channel, under Utility > Channel Set > Output Set, the mode is on
  Normal and the range on Auto, or Beamfind sets nothing on that channel (UG pp. 2-88 and 2-90 to
  2-93).
- **Stopping it at the panel:** if unsure, use the power switch. Otherwise, if the keys do nothing,
  press Help once, briefly, which gives the panel back (UG p. 1-9). Then press a channel's Output key
  only if it's lit. It toggles (UG p. 1-6).
- `guide/rigol-dg1000z.md` has the rest.

### Rigol DG800 and DG900 (`rigol_dg800`)

A DG811, DG812, DG821, DG822, DG831, DG832, DG952, DG972 or DG992. Not a DG800 Pro or DG900 Pro.
UG is Rigol's *DG800 User's Guide*, UGB11102-1110. It's as for the DG1000Z but for this:

- **Say first that we haven't tested this driver on a real generator yet,** its turn-off
  included.
- USB is the usual way. Its network port is a USB adapter that the user plugs in (UG p. 3-2), with
  the address under Utility, Interface, LAN.
- **A DG811, DG821 or DG831 has one channel:** `CH1` alone in `limits` and `wiring`. With Rigol's
  option for the second one, give both.
- No PA1011 to ask for. The sockets on the back are the same, and as live.
- **Have the user check these.** Under CoupleSet in the channel's settings, every coupling and Track
  Mode are off (UG pp. 2-85 to 2-88). Neither channel is on Sequence, PRBS or RS232, which switch
  the other channel too (UG p. 2-30).
- **Stopping it at the panel:** if unsure, use the power switch. Otherwise press Help/Local once,
  which gives the panel back (UG p. 3-1). Then press a channel's Output key only if it's lit. It
  toggles (UG p. 1-4).
- `guide/rigol-dg800.md` has the rest.

### Keysight 33210A and 33220A (`keysight33220a`)

Agilent's too. A is the *33220A User's Guide*, 33220-90002.

- **Say first that we haven't tested this driver on a real generator yet,** its turn-off
  included. Step 5's `unconfirmed` question is about that.
- USB, its network port or GPIB: let the user choose. USB is the simplest. If its serial number is
  nothing but zeros, its network port is out.
- Give `high`, `low` and `load` for `CH1`, its only channel. `load` is `high_z`, or 1 to 10,000 ohms.
- `wiring` needs `CH1`, and asks for three sockets: `SYNC` at the front, and at the back
  `TRIGGER_OUT`, which is Trig In/Out, and `CLOCK_OUT`, which is 10 MHz Out and only there with
  option 001. **Sync is live from the factory, also with the output off,** and Beamfind doesn't
  switch any of them. Connect them only to inputs that can take 5 V.
- **Have the user check** that Range is on Auto under Utility, Output Setup, or Beamfind sets
  nothing (A p. 66).
- **Stopping it at the panel:** if unsure, use the power switch. Otherwise, if the keys do nothing,
  press Local, which is the Graph key (A p. 3). Then press Output only if it's lit. It toggles (A
  p. 66).
- `guide/keysight33220a.md` has the rest.

## Scope

It has no limits, no timer and, but for a generator inside it, no switchable outputs. A Tektronix's PROBE COMP stays on after
`bench_safe` (user manual 077-0724-00, p. 38), and so does the test signal of a Rigol DS1000Z,
DHO800 or DHO900 or a Siglent SDS800X HD, 1000X HD, 2000X HD, 2000X Plus or SDS1000X-E. On
those it's a best guess whether a recording is new: say so once, and point to
`guide/rigol-ds1000z.md`, `guide/rigol-dho800.md`, `guide/siglent-sds800x-hd.md` or
`guide/siglent-sds1000x-e.md`. An SDS1202X-E is added by its network port only.
**A Rigol MSO5000 or MHO900 may have a generator, as an option. Never have anybody press GI or
GII to find out: that can switch an output on.** Ask the question that `bench_identify` puts
first in its notes, before you add the scope. With the option its driver ends in `_s`, and an
MHO98's always does. More is in `guide/rigol-mso5000.md` and `guide/rigol-mho900.md`.
**A Keysight InfiniiVision may have a generator, as an option. Never have anybody press Wave Gen
to find out: that can switch the output on.** Ask the question that `bench_identify` puts first in
its notes, before you add the scope. With the option its driver is `keysight_infiniivision_s`,
which reads the output and switches it off. More is in `guide/keysight-infiniivision.md`.
**A DS1000Z-S Plus, DHO914S or DHO924S has a generator.** Beamfind reads it and switches it off,
and so does `bench_safe`. Nothing here can turn it on or set it: the user does that at the scope.

## On a serial port: a meter, a load, or a Korad, OWON or E3631A supply

It must say who it is before it's added. Keep it on. **First have the user check a
meter's leads.** Warn that opening a port can reset some boards, and have them check the
port, driver and cable. Then call `bench_identify_port` with the driver and line
settings from its section.

If there's no answer, follow `reason`. For a load, correct its panel, not its settings.
Each call needs another approval. **Try several speeds only through `other_speeds`.**

**An HP 34401A can be on a USB-serial cable too** (`hp34401a`; pages of the *34401A User's
Guide*, 34401-90004). Before the call:

- **Ask whether the meter was changed to give pass/fail signals on pins 1 and 9 of its RS-232
  connector.** If so, stop: RS-232 can then damage it (p. 148).
- The cable to it has to be a null modem that crosses DTR and DSR too (pp. 149 to 151). With
  three wires the meter hears and never answers.
- **Before LOCAL is pressed, nothing may be in the amps jack (I), front and rear, that a
  measurement could disturb, and nothing on VM Comp that a 5 V pulse could set off.** In local the
  meter measures by itself. Have the user look, then press LOCAL if `Rmt` is lit.
- Then Shift, and `<` for the menu, and go to E: I/O MENU. 2: INTERFACE has to say RS-232 and
  5: LANGUAGE SCPI. Give `baud` and `parity` as in 3: BAUD RATE and 4: PARITY. From the factory
  they're 9600 and `even` (pp. 148, 163 and 164). `data_bits` is 7, or 8 if the parity is
  `none`, and `stop_bits` always 2. Beamfind doesn't take 300 or 600 baud: have the user set
  9600.
- 1: HP-IB ADDR must not say 31, or the meter sends readings by itself (p. 91).
- It gives 0 for its serial number, so step 4 goes by its firmware: compare `firmware` with
  8: REVISION in its D: SYS MENU (p. 89). With two of them, only the cables tell them apart.

**A Keithley 2000 can be on one as well** (`keithley2000`; pages of its *User's Manual*,
2000-900-01 Rev. F). Before the call:

- The cable to it is a straight one, not a null modem (p. 4-8). If a reply comes garbled, have
  the user try one that connects only pins 2, 3 and 5.
- The user presses SHIFT, then RS232, which has to say ON. That switches GPIB off (p. 4-3). With
  ▼ they see BAUD, FLOW and TX TERM. TX TERM has to be LF (p. 4-7).
- Give `baud` as in BAUD: 4800 from the factory (p. 4-6). `data_bits` is always 8, `parity`
  `none` and `stop_bits` 1. Beamfind doesn't take 300 or 600 baud: have the user set 9600.

**A Fluke 8845A or 8846A, or a Tektronix DMM4040 or DMM4050, can be on one too** (`fluke8846a`;
pages of Fluke's *8845A/8846A Programmers Manual*, Rev. 3). Before the call:

- The cable to it is a null modem (p. 12). In the menu for its port (PORT IF) the user chooses
  RS232 as the port (p. 4), and for it COMPUTER, not TERMINAL (p. 8), no flow control, and an end
  of line of LF or CR LF (p. 7). The command set, under INSTR SETUP and COMMANDS, has to be the
  8845A/8846A's, or a Tektronix's own (p. 17).
- Give `baud`, `parity`, `data_bits` and `stop_bits` as in that menu. From the factory they're
  9600, `none`, 8 and 1 (p. 6).

## On a network port of its own

An instrument can be on one if its driver has a row in `supported` whose `connects_by` is
network and whose `sends` doesn't name an adapter. One that does is for a GPIB adapter, which
is the next section. A Tektronix MSO/DPO2000 or 2000B needs a DPO2CONN module for that, an
AFG2021 option GL, and a Rigol DG800 or DG900 a USB network adapter. For a Rigol DP800 you
propose USB first (its section says why). **A Rigol DS1000Z's or DS1000Z-E's USB cable has to
be out first, and stay out:** with it in, an owner's scope didn't answer on its network port.
Most of these instruments have USB too, and the AFGs GPIB: see "Behind a network adapter".
Ask the user which one they want, since only one can be in the bench file. For the network,
ask for the instrument's own IPv4 address, from its network menu (an AFG's: Utility, I/O
Interface, Ethernet. A Siglent SDG's: Utility, page 2, Interface. There LAN State has to be
On, and LAN Setup has the address and DHCP, which is off from the factory. A Siglent SDM's:
Utility, I/O Config, LAN Settings. A Rigol DG1000Z's: Utility, I/O Config, LAN. A DG800's:
Utility, Interface, LAN. A Keysight 33210A's or 33220A's: Utility, I/O, LAN). It should be a fixed one. Tell them that everybody on that network
can operate it too, and turn an output on, without a password and without Beamfind's prompts.
Then call `bench_identify_network` without `link`, with `sends` and `note` from the driver's
row in `supported` that connects by network. If nothing comes, follow `reason`. Each call
needs another approval.

## Behind a network adapter

For now that's an HP or Agilent 66xx supply, an HP E3631A supply, an HP 34401A, 3456A, 3457A or 3478A meter, a Fluke
8845A or 8846A, a Tektronix DMM4040 or DMM4050, a Keithley 2000, 197,
175, 195 or 195A meter, an HP 5335A counter, a Keysight 33210A or 33220A, an AFG3021B, an AFG2021 with option GL, or a Tektronix TDS 540C, 754C or 784C, or 2445B,
2455B, 2465B or 2467B scope, or an HP 3488A relay switch, on a GPIB adapter that speaks VXI-11. Beamfind never searches
the network or the bus, so ask the user for:

- **the adapter's IPv4 address,** from their router or the adapter's own display or manual.
  It should be a fixed one.
- **the GPIB address set on the instrument:**
  - An HP 34401A shows it when it's switched on. Switching it off and on puts its settings
    back (p. 101), so if it's in use, look in the menu. It's 22 from the factory, and 31
    can't be used. To look it up or change it, press Shift, then `<` for the menu, and go to E: I/O
    MENU, 1: HP-IB ADDR. There, 2: INTERFACE has to say HP-IB / 488 and 5: LANGUAGE has to
    say SCPI (*34401A User's Guide*, 34401-90004, pp. 91, 161, 162 and 165). For its RS-232
    port see "On a serial port".
  - A Fluke 8845A or 8846A, or a Tektronix DMM4040 or DMM4050, has 1 from the factory. In the
    menu for its port, IEEE488 has to be the port, and the address is there too (pp. 4 and 17).
    The command set, under INSTR SETUP and COMMANDS, has to be the 8845A/8846A's, or a
    Tektronix's own (p. 17). Have the user look at that before the call. Set to the 8842A's,
    the meter goes back to DC volts and its other power-on settings when it's asked who it is
    (p. 86), which can open a circuit in current.
  - An HP E3631A shows it as it's switched on: 5 from the factory. Under I/O Config it has to say
    HPIB / 488, and there the address can be looked up and changed (*User's Guide*, E3631-90002,
    pp. 66 to 68). For its RS-232 port see "On a serial port".
  - On an HP 3456A, pressing RESET shows it for a second, but puts all the meter's settings
    back: ask before they do. An HP 5335A shows it when it's switched on.
  - An HP 3457A shows it after the blue SHIFT key and ADRS: 22 from the factory.
  - An HP 3478A shows it after LOCAL, then the blue SHIFT key and then SRQ: 23 from the
    factory. LOCAL comes first, since SHIFT is locked in remote. The address is set
    with small switches at the back.
  - A Keithley 197, 197A, 175 or 175A has it on small switches at the back, marked 1, 2, 4, 8
    and 16, which add up: 20 from the factory, or 24 on a 175. The last one has to be at
    ADDRESSABLE. It reads them only as it's switched on, and it has to run on line power. A
    195 or 195A shows it as it's switched on, or after PRGM and 3, and ENT leaves it as it
    is: 16 from the factory. With 40 or 41 it only talks.
  - A Keithley 2000 shows it as it's switched on, or after SHIFT, GPIB and ENTER: 16 from the
    factory. ENTER once more shows LANG, which has to say SCPI (*User's Manual*, 2000-900-01
    Rev. F, pp. 2-16 and 4-4). For its RS-232 port see "On a serial port".
  - A Keysight 33210A or 33220A shows it as it's switched on, or under Utility, I/O: 10 from the
    factory (A p. 136).
  - An AFG has it under Utility, I/O Interface, GPIB, and has to be set to Talk/Listen there.
  - A TDS has it under SHIFT, UTILITY, System, I/O, Port GPIB, Configure, and has to be set
    to Talk/Listen there. A 2465B needs Option 10. It shows the address in its diagnostic
    menu, as GP EXER 11, and GP EXER 12 has to say TALK LISTEN. The guide page
    `guide/tek-2465b.md` says how to get there.
  - An HP 3488A shows it after LOCAL and then ADRS. It has it on switches at the back, up is
    1, and the leftmost has to be down: 9 from the factory. It reads them only as it's
    switched on or reset, which opens every relay, so ask first what's wired to it.
- **whether another program is using that bus.** If so, wait until it's done.

Then call `bench_identify_network`, with `sends` and `note` from the driver's row in
`supported`. The link for GPIB address 1 is `gpib0,1`. If nothing comes, follow `reason`.
Each call needs another approval.

**In place of step 4:** is `adapter` the user's own? Does the bus cable lead to this
instrument, and is its address the one in `link`? **The HP 3456A, 3478A and 5335A can't say
who they are,** so also: does `heard` fit what the display showed? A number from either meter has no
unit, and may be from a while ago. **The others give their model,** and it has to be the one in front
of the user. An HP 34401A gives 0 for its serial number, so its firmware has to do. The
question put the meter in remote, so have the user press LOCAL (the Shift key) first. Then
compare `firmware` with 8: REVISION in its D: SYS MENU (p. 89). If anything doesn't fit,
stop. An adapter that doesn't answer `*IDN?` itself can't be used yet. For one whose serial
number is 0, or an instrument that can't be heard, the user can write the entry by hand:
`guide/bench-file.md`, "An instrument behind a network adapter".

- **An HP 5335A is heard only while it measures.** Before the call, have the user connect a
  signal of up to 5 V to input A, choose FREQ A and turn the gate knob down.
- **An HP 3478A is heard only while it measures by itself.** Before the call, have the user
  check that its CAL ENABLE switch is off. Then ask what's wired to the Voltmeter Complete
  connector at its back: each measurement gives a pulse there, which can make a scanner
  switch. Only then do they press LOCAL and INT TRIG.
- For an HP 34401A, an HP 3457A, an HP 3478A, a Keithley 2000 or a Fluke 8845A or its kin, `wiring` needs `volts`,
  `current` and `vm_comp`: see the end of "Meter". For an HP 3456A or an older Keithley it needs `input`, and for an HP 5335A `input_a`, `input_b` and `rear`. A TDS
  or 2465B needs none. For an HP 3488A see "Relay switch". All of these have no limits, timer or off tool, and `bench_safe` skips
  them. A 66xx supply, an E3631A and an AFG have them all: see "Supply" and "Generator".
- If the adapter gets a new address later, call `bench_identify_network` there, then change
  `address` with `bench_file_edit`. A new GPIB address is a new `link`, the same way. But an
  instrument with outputs is removed and added again for that.

## Behind an AR488

That's a GPIB adapter that people build from an Arduino. It's on USB, and shows under
`serial_ports` as a board or a cable. For now an HP 3488A and an HP 34401A can be behind one.

- **For an HP 34401A, say first that nobody has tried it this way yet.** For both, say that
  opening its port restarts the board, so the instrument may go back to local. A 3488A's relays
  stay as they are.
- **Only this one instrument may be on the adapter,** and no other controller. Ask, and don't
  go on before that's so.
- Its firmware has to be 0.53.20 or later. Have the user close every other program that uses
  the port. If the lab machine runs ModemManager, have them put in the rule that
  `~/.local/bin/beamfind udev-rule --cable` gives for that port first, and then plug it in again.
- Ask for the instrument's GPIB address: "Behind a network adapter" says where each shows it.
- Call `bench_identify_port` with `link`, such as `gpib0,9`, and `sends` and `note` from the
  driver's row in `supported` that connects by `AR488`. The line settings are always `baud`
  115200, `data_bits` 8, `parity` `none`, `stop_bits` 1 and `flow_control` `none`, whatever the
  instrument's own are.
- **In place of step 4:** the model has to be the one in front of the user. For an HP 34401A
  compare `firmware` too, as in "Behind a network adapter".
- Copy `add` into `after`, with no line settings and no `instrument_serial`. Then go on with
  "Relay switch" or "Meter".
- To change the GPIB address later, remove the entry and add it again.
- `guide/bench-file.md`, "An instrument behind an AR488", has the rest.

## Behind a UsbGpib

That's a GPIB adapter of XyphroLabs. `bench_scan` names it among the USB instruments, and only
while its instrument is on. For now an HP 3488A, an HP 34401A and a TDS 540C, 754C or 784C can
be behind one.

- **Say first that nobody has tried this with a real one yet.**
- If the note says that AutoID is on, or the serial number is short, do what it says first.
  `guide/bench-file.md`, "An instrument behind a UsbGpib", has the lines to switch AutoID off.
  The user runs them, with nothing wired to an HP 3488A's relays.
- **Only this one instrument may be on the adapter.** Ask, and have the user close every other
  program that uses it.
- Ask which instrument it is, then call `bench_identify` with its `driver`. Another driver
  asks another question, so never try one after the other: name only what the user says.
- **In place of step 4:** the model has to be the one in front of the user, and the address in
  `link` the one set on the instrument.
- Copy `add` into `after`, with no `instrument_serial`. Then go on with "Relay switch", "Meter"
  or "Scope". An HP 34401A needs `wiring` with `volts`, `current` and `vm_comp`.

## Meter

A Keysight 34460A, 34461A, 34465A or 34470A and a Siglent SDM connect by USB or their own network port, an HP 34401A,
a Fluke 8845A or 8846A with its Tektronix kin, and a Keithley 2000 through a network adapter or on a serial cable, and an HP 3457A or 3478A and the
older Keithleys through a network adapter. Their points are at the end of this section. The others are for any other meter on
a serial cable.

- Its `driver` is the one that `supported` lists its model under: `dmm4020`,
  `fluke8808a` or `fluke45`. One that answers `FLUKE, 45` in emulation mode is `fluke45`.
- Its cable must have a single port and a unique USB serial number.
- Ask which cable is the meter's. If there are several and the user can't tell, have
  them unplug the others that nothing is using, then scan again.
- Match `baud`, `data_bits`, `parity` and `stop_bits` to its RS-232 menu. For any that
  the user doesn't know, offer the factory's and say that's what it is: 9600, 8, `none`
  and 1.
- If the port isn't a `/dev/ttyACM` one, which ignores the speed, and the user doesn't
  know the speed, give the first of its row's `speeds` in `supported` as `baud`, the rest
  as `other_speeds`, and `sends_with_other_speeds` as `sends`. One approval covers them
  all.
- `flow_control` must be `none`. Have the user turn off print-only mode.
- **A meter doesn't answer while its menu is open.** Have the user close it before the
  first call, and again after looking anything up.
- Have the user look which current jack holds the lead: `current_jack` is `10A`, `mA` or
  `none`.
  **Never wire both current jacks, or put a current input across a source.** A lead left
  in one shorts what it touches. The mA jack takes 200 mA on a DMM4020 and 100 mA on a
  Fluke 45, the 10 A jack 10 A.
- `wiring` needs `volts`, `current` and `connector`, unused inputs too. Connect only the
  USB-serial cable to the DB-9.
- It has no limits or timer. **`bench_safe` skips it, and it has no off tool. Have the
  user isolate the circuit before moving any lead.**

For a Keysight 34460A, 34461A, 34465A or 34470A (`keysight34461a`):

- **A 34470A only by its network port,** since nobody has named its USB ID yet. If `bench_scan`
  shows one, ask the user to send us its `support_request`. A 34460A's network port is an option.
- `current_jack` is `3A`, `10A` or `none`: have the user look, front and rear. A 34460A has only
  the 3 A one, at the front. In current,
  autorange measures on that jack. **A lead left in one may short what it touches.**
- `wiring` needs `volts`, `current` and `vm_comp`. **The rear VM Comp connector gives a
  3.3 V pulse after each measurement,** so ask what's connected to it.

For a Siglent SDM3045X, SDM3055, SDM3065X, SDM4055A or SDM4065A (`siglent_sdm`), also with `-SC`
at the end of its name:

- **Say first that we haven't tested this driver on a real meter yet.** Step 5's `unconfirmed`
  question is about that.
- **Before the first call, have the user switch its second display (Dual) off.** Beamfind can't
  see that display. If it shows current, a setting can open the circuit in the amps jack.
- **An SDM4055A or SDM4065A only by its network port,** since nobody has named its USB ID yet. If
  `bench_scan` shows one, ask the user to send us its `support_request`.
- Propose its network port for an SDM3045X too. By USB, Beamfind knows only the IDs of some
  SDM3055 and SDM3065X. **`f4ec:ee38` is also the ID of some Siglent generators,** so `bench_scan` names
  both, and `bench_identify` tells which it is.
- `current_jack` is `10A` or `none`: it has one amps jack (I), so have the user look.
- `wiring` needs `volts`, `current` and `vm_comp`. **The rear VM Comp connector gives a pulse
  after each measurement,** so ask what's connected to it.
- On an -SC Beamfind gives only the status while the scanner card is on, so have the user
  switch that off.
- **Its display stands still after any call, so it can show an old value.** Only its Shift key
  gives the panel back. Tell the user, and call `bench_release` before they use the panel. An
  SDM4055A or SDM4065A gets it back after a call. That erases a data log in its memory: ask
  whether one is there.
- **Above 7 A, an SDM4055A or SDM4065A needs 30 seconds off after 30 seconds on.** Tell the user.
- An SDM3055X-E, SDM3055A or SDM4075A isn't supported yet: see the last section.
- `guide/siglent-sdm.md` has the rest.

For an HP 34401A (`hp34401a`), once "On a serial port", "Behind a network adapter", "Behind an
AR488" or "Behind a UsbGpib" has found it:

- `wiring` needs `volts`, `current` and `vm_comp`. Leave out `current_jack`: it has only one.
  Have the user look at the amps jack (I), front and rear, and put what's there in `current`.
  **That jack probably conducts to LO in every function,** so a lead left there may short
  what it touches, and a change of function may open that circuit.
- **The rear VM Comp connector gives a 5 V pulse after each measurement,** so ask what's
  connected to it.
- **Its display stands still in remote, so it can show an old value.** Over GPIB that's after any
  call, and only its LOCAL key, the one marked Shift, gives the panel back. Over RS-232 the panel
  comes back after each call, but not while a session holds the meter. Tell the
  user, and call `bench_release` before they use the panel.

For a Fluke 8845A or 8846A, or a Tektronix DMM4040 or DMM4050 (`fluke8846a`), once "On a serial
port" or "Behind a network adapter" has found it:

- **Say first that we haven't tested this driver on a real meter yet.** Step 5's `unconfirmed`
  question is about that. Their own network port can't be used yet.
- **It has two amps jacks,** a small one at the front and the rear, and 10 A at the front. Have the user
  look at all three, and read the small one's label: 400 mA, or 100 mA on an older meter. `current_jack`
  is the one with the lead, `400mA`, `100mA` or `10A`, or `none`, and `current` says what's there. With
  `100mA` Beamfind doesn't use the 0.4 A range. They probably conduct to LO in every function, so a lead left there may
  short what it touches.
- **Have the user switch the second display off** (2ND MEAS), and null and mx+b too.
- `vm_comp` is the rear TRIG I/O connector, which gives a pulse after each measurement: ask
  what's connected to it.
- `guide/fluke-8846a.md` has the rest.

For a Keithley 2000 (`keithley2000`), once "On a serial port" or "Behind a network adapter" has
found it:

- **Say first that we haven't tested this driver on a real meter yet.** Step 5's `unconfirmed`
  question is about that. If the first reading ends with an error after about 20 seconds, and
  the next result names error -113, the meter doesn't know the command for a new reading. Then
  Beamfind can't read it: ask the user to report that.
- `wiring` needs `volts`, `current` and `vm_comp`. Leave out `current_jack`: it has only one.
  **Have the user take every lead out of the AMPS jack,** which probably conducts to the front LO
  in every function. Put what stays there in `current`. In current it measures only with
  INPUTS at the front.
- **The rear TRIGGER LINK connector gives a pulse after each measurement,** and that's the
  `vm_comp`: ask what's connected to it.
- **If it has a scanner card,** its relays are the user's. During a scan Beamfind gives only the
  status, and while a channel is closed it doesn't change the function.
- Over GPIB the question put the meter in remote, and only its LOCAL key gives the panel back.
  Over RS-232 the panel stays in use.
- `guide/keithley-2000.md` has the rest. A 2010 or 2015 isn't supported yet: see the last section.

For an HP 3457A (`hp3457a`), once "Behind a network adapter" has found it:

- **Say first that we haven't tested this driver on a real meter yet.** Step 5's `unconfirmed`
  question is about that.
- **Ask whether they've saved its calibration.** It's in a memory that a battery keeps. If not,
  suggest it before you go on, with a program made for that. It can't run beside Beamfind, since
  both use the same adapter.
- `wiring` needs `volts`, `current` and `vm_comp`, which is the Voltmeter Complete connector at
  the back. There's no `current_jack`.
- **It can't say which function it's in.** `<unit>_measure` sets one each time. What
  `<unit>_read` gives has no unit.
- `guide/meter.md`, "The HP 3457A, behind a network adapter", has the rest.

For an HP 3478A (`hp3478a`), once "Behind a network adapter" has found it:

- **Say first that we haven't tested this driver on a real meter yet.** Step 5's `unconfirmed`
  question is about that.
- **Have the user check that the CAL ENABLE switch at the front is off,** before the first call:
  its slot upright is on. It protects the calibration. While a program of theirs reads or
  restores the calibration, Beamfind mustn't use the meter.
- `wiring` needs `volts`, `current` and `vm_comp`, which is the Voltmeter Complete connector at
  the back. There's no `current_jack`. Have the user look at the A
  terminal, and put what's there in `current`. **It probably conducts to LO in every function,**
  so a lead left there may short what it touches.
- **Any call puts the meter in remote,** and only its LOCAL key, pressed without the blue SHIFT
  key, gives the panel back.
- `guide/meter.md`, "The HP 3478A, behind a network adapter", has the rest.

For a Keithley 197, 197A, 175 or 175A (`keithley197`), or a 195 or 195A (`keithley195`), once
"Behind a network adapter" has found it:

- A 197 and a 197A are confirmed. **Of a 175, 195 or 195A say first that nobody has tried
  one yet.** Step 5's `unconfirmed` question is about that.
- The meter gives its model number and no serial number or firmware. A 197A says 197, and a
  175A should say 175.
- `wiring` needs `input`: ask what its leads are on. There's no `current_jack`.
- **On a 197A or 175A, have the user check that the CALIBRATION switch at the back is on
  DISABLED.**
- On a 197 or 175 only the user can choose amps, at the panel. A 195A needs its Model 1950
  option for AC volts and amps. **A lead left in a jack for current may short what it touches.**
- **The question put the meter in remote.** On a 197 the buttons for the function, AC/DC
  and the ranges work then, but its REL and dB keys do nothing: use `rel` and `db` in their
  place. On a 195A nobody has tried its keys. If they don't work, switching it off and on
  gives them back. That puts it in DC volts, so ask first what's on its amps jack.
- `guide/keithley-197-195.md` has the rest.

## Load

The first points are an OWON's. A BK Precision 8500 or ITECH IT8500+ has its own part below,
with what's said here about the source, the limits, their preview and the timer.

- First ask for the model on its front panel. An OEL85, such as the OEL8511, isn't
  supported yet: stop, and see the last section.
- It needs a USB-C data cable from its **front** port. Other devices look the same in the
  scan, so have the user confirm the port. The load must stay there.
- **Or a USB-RS232 cable to its rear DB9 socket, with only three wires:** pins 2, 3 and 5.
  Before that cable is plugged in, ask the user what it is. **A ready-made RS-232 cable
  must never go there,** since the other pins are trigger lines and RS-485 (OWON
  *OEL15/30/60 Series User Manual*, V1.0.5, p. 23). `guide/load.md` has
  the wiring, and what to measure first. If they aren't sure, stop there. With that cable,
  the load's USB cable stays unplugged.
- If the port is missing or unusable, `brltty`, a braille program, may have it.
- Use `driver="owon_oel"`, `baud=115200`, `data_bits=8`, `parity="none"`, `stop_bits=1`
  and `flow_control="none"`, always. Its panel must be set to SCPI and 115200 baud (same
  manual, p. 19).
- **It draws current from its source while its input is on.** Record that source as
  `INPUT`. Ask the user to limit the source's current too. If it's a battery, say that
  Beamfind doesn't stop a discharge at a low voltage: never leave it unattended.
  Offer `timer_default_s` then: without it a turn-on has a timer only if the user asks for one.
- `INPUT` needs three limits. They bound what Beamfind allows, and one with a number is the
  load's own shutoff too.
  **Current and power can go over them briefly.** Suggest `volts` a little above the
  source's highest, at least 1 mV, `amps` no more than the source and wiring can safely
  give, and a safe `watts`. Each is above 0 and at most the model's rating, or `"none"` for
  that rating.
  Shutoffs round down to 1 mV, 1 mA and 1 mW, and must be at least that.
- Preview them as for a generator:

  ```json
  {"proposed":{"driver":"owon_oel","limits":{"INPUT":{"volts":30,"amps":2,"watts":30}}}}
  ```

- Beamfind runs its timer. Tell the user the generator's conditions and have them make
  its check here too.
- **Panel warning:** a restart or a reading takes control. That sends the panel to its
  home screen and cancels an edit there. Warn before either.
- **Stopping it at the panel:** if unsure, disconnect the source. The input stays on,
  and draws again when the source returns. Otherwise press SHIFT, then On/Off, only if
  the lock icon shows. Then press On/Off once, only if the screen shows ON. It toggles
  (same manual, pp. 5 and 17).

### BK Precision 8500 and ITECH IT8500+ (`bk_8500`, `itech_it8500`)

A BK 8500, 8502, 8510, 8512, 8514, 8518, 8520, 8522, 8524 or 8526, which isn't the newer 8500B,
or an ITECH from IT8511+ to IT8516C+. M is BK's *8500 Series DC Electronic Loads* user manual,
version 032218, and U is ITECH's *IT8500plus Series User Manual*, version 2.2.

- **Ask about the cable before anything is plugged in.** The socket on its back looks like RS-232
  but has TTL levels, and an ordinary RS-232 cable can damage the load (M p. 46, U p. 65). It has
  to be the maker's own adapter: IT-E132B for a BK, IT-E122 for an ITECH over USB. Only an
  IT8513B+, IT8514B+, IT8514C+ or IT8516C+ has real RS-232, and USB too. **If the user isn't sure
  what the cable is, stop there.**
- **Say that nobody has tried this driver on a real load,** its turn-off included. Step 5's
  `unconfirmed` question is about that.
- **Nothing is connected to its input** until it has been added and checked.
- **Have the user set these at the load.** You can't read any of them:
  - **So that it doesn't come up with its input on after a power cut:** on a BK, INPUT RECALL off,
    under Shift and 0, CONFIG (M p. 12). On an ITECH, POWER-ON at RST, under Shift and 8 (U p. 23).
  - On a BK, parity NONE and address 0 (M pp. 13 and 49). On an ITECH, PROTOCOL at FRAME, address 0
    and RUNMODE at NORMAL (U p. 24).
  - The load's own timer off: LOAD ON TIMER (M p. 14), or TIMER under Shift and 9 (U p. 25).
- Give `baud` as in its menu: 4800, 9600, 19200 or 38400. An ITECH has 9600 from the factory (U
  p. 67). `data_bits` is 8, `parity` `none`, `stop_bits` 1 and `flow_control` `none`, always. It has
  no `other_speeds`: each call asks once, at one speed.
- **For step 4,** a BK shows its serial number if Shift is held during SYSTEM SELFTEST, and then the
  arrow keys (M p. 70). An ITECH shows it with Shift and 7 (U p. 14).
- **At its limits it doesn't always shut off.** A BK shuts off only above its volts. At its amps and
  watts it holds and goes on drawing (M pp. 43 and 44). An ITECH shuts off at volts and amps, and
  holds at its watts (U pp. 41 and 42). So the source needs a current limit of its own. Its settings
  round down to 0.01 V, to 0.001 A or 0.01 A by the model, and to 0.001 W on a BK or 0.01 W on an
  ITECH. Each limit has to be at least that, or no turn-on works.
- **Each turn-on leaves the load's own limits low.** Its panel then takes no higher setting until
  the user sets them again (M pp. 13, 43 and 72).
- **An ITECH, before its first turn-on, with nothing connected:** under Shift and 9, PROTECT, have
  the user **first write down what A-LIMIT, A-LIM POIN, A-LIM DELAY and MAX POWER say now,** and
  tell you (U p. 25). Then they switch A-LIMIT on, and set A-LIM POIN to 3.000 A and A-LIM DELAY to
  3 s. Then call `load_status`. With 150.00 W it has to say "The load's shutoff for amps (A-LIMIT)
  is on: 3 A, 3 s. The load holds the power at 150 W (Max-P)." **If a number differs from the panel,
  turn nothing on,** and help the user send that as a report. Nobody has checked the units of those
  two yet. Afterwards they set A-LIMIT back. Each turn-on leaves both at the approved amps and
  watts, so they keep what they wrote down, to set them back at the panel.
- **One adapter, one load.** Beamfind asks a load who it is when it opens the port, and not again
  while the adapter stays plugged into the computer. Before the user moves it to another load, turn
  the input off. Then they pull the adapter out of the computer, move its other end, and plug it in
  again. Another load needs its own entry, and two entries can't share an adapter: with `usb_port`,
  have them take another USB port for it, and with `usb_serial`, remove the first entry before.
- **Stopping it at the panel:** if unsure, disconnect the source. Otherwise, if it shows Rmt, press
  Shift and Local on a BK (M p. 50), or Local on an ITECH (U p. 19). Then press On/Off once, only if
  the display doesn't show OFF. It toggles.
- `guide/bk-8500.md` has the rest.

## Relay switch

For an HP 3488A (`hp3488a`), once "Behind a network adapter", "Behind an AR488" or
"Behind a UsbGpib" has found it:

- It's confirmed on one 3488A with a 44470A, a 44471A and a 44472A, so it takes no
  `unconfirmed`.
- **Say first that closing a relay never asks,** whatever is wired to it. A source that
  feeds a board or a load through a relay is turned off first, and turning it on asks as
  always. One that only goes to a meter's volts input or a scope can stay on.
- It has `parts` in place of `wiring`, and no limits. **It can be added with none:** if
  nothing is wired yet, or the user doesn't know which lead is which, leave `parts` out.
  The bench test finds the leads with a meter in ohms.
- Its status tool shows the card in each slot. Only a 44470A, a 44471A and a 44472A are used.
  Have the user read the numbers off the cards, since a 44477A and a 44478A pass for others.
- **Ask what's on the common, and what's on each channel.** A 44470A is one selector, and
  a 44472A is two, `00` to `03` and `10` to `13`. Each relay of a 44471A is a part of its own.
  Use the user's own words as names. They show on the unit's display, which has letters,
  digits, spaces and + - . , / ( ) = only, and room for 13 characters at once.
- Ask whether two outputs come together on one common. Beamfind opens the old one first, but
  a relay can stick, so each source needs a current limit that its short can take. If two
  cards share a common, such as the same meter, only one of them can be a part for now.
- For each part `bench_file_edit` has a line like
  `"meter": {"common": "3456A", "positions": {"+6 V": "306", "+18 V": "307"}}`. To add one
  later, give `{"meter": null}` in `before.parts`. To move a label, copy the part from
  `bench_file_read` into `before.parts` and give it whole in `after.parts`.
- `guide/hp3488a.md` has the ratings and the rest.

## Later changes

First call `bench_file_read` again. After an edit, restart as in step 8.

- **Limits** change through the instrument's own tools, such as `afg_limits_lower` and
  `afg_limits_raise`, without a restart. Finish any pending one first. Before a raise,
  check the wiring again. A generator's new `load` is a raise, and CH1 must read off.
  Tighten and loosen in separate calls.
- **Wiring and `current_jack`** change through `bench_wiring`, without a restart. Write what
  the user tells you, never what you suppose.
- **A relay switch's `parts`, `wiring_date`, `timer_default_s`, line settings,
  `unconfirmed` and `fixture_revision`** change through `bench_file_edit`. Give only
  what changes: old in `before`, new in `after`. A missing `unconfirmed` is false. To take a
  `timer_default_s` out, give null in `after`. If a meter is silent, first check its power, cable and menu.
- **To remove one,** turn its outputs off first and verify it. Copy all its settings into
  `before`, and leave out `after`. To change a USB serial number, cable or driver, remove
  it, then add it again. On another cable or port one restart at the end is enough. The
  same USB device needs one in between, and Beamfind says so.
- **If one can't be read,** because it's gone, broken or switched off, `bench_file_read` has
  a text for it in `unread`. Read it to the user, and ask whether it can be switched on
  instead. If they want it gone as it is, copy the text into `without_reading_outputs`.
  Never do that only to get a restart through.
- **If a status says the serial number doesn't match,** compare the label as in step 4.
  Never copy the error's number without that. Only if the file is wrong, change
  `instrument_serial` the same way. This works only if Beamfind never controlled the
  instrument. Its outputs could be on: have the user look.
- **If a load doesn't answer,** ask whether it's switched on. If so, treat its input as
  on: the user stops it at the panel. If not, have them switch it on, then read its
  status.
- **If a load blocks a restart,** read why. Set aside: run `bench_safe` and verify off.
  Panel taken back: ask the user to approve `bench_reclaim` when ready. On, or a timer
  pending: call `load_input_off` and verify off. Then `bench_release` it and restart.
- **If a load is in another USB port,** suggest moving it back. To keep the new one,
  first have the user check at the panel that its input is off. Scan, call
  `bench_identify_port`, compare the serial number and change `usb_port` with
  `bench_file_edit`. **Right before the restart, have them check the input again.** If
  only the load keeps Beamfind from restarting, finish other calls and run `bench_safe`.
  Verify that every grant ended and every other output reads off, and have every session
  release its holds. Only then, the user checks the input again and runs
  `~/.local/bin/beamfind restart --force` on the lab machine. It can restart a busy
  bench. Check it afterwards.

## An instrument Beamfind doesn't support

Point the user to
[Please support this instrument](https://github.com/timothybrown/beamfind/issues/new?template=please-support.yml).
Give them the scan's `support_request` to fill in, check and send, or help them write the
USB IDs and names, with no serial number, not even in an `*IDN?` reply. Never share the
full scan.
