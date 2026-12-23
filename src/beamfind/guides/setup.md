# Set up the bench

Lead the user through this in order, in plain words. Ask only what Beamfind can't know,
a question or two at a time.

- **Never treat the chat as approval.** Claude Code asks the user about each marked
  tool. First say what the call does. Have the user read every value in the prompt, and
  scroll up if it says there are more lines. Never answer it yourself.
- Never edit `bench.toml` by hand, or restart Beamfind in any way but step 8's.
- Don't guess a missing detail. If a call is refused, follow the refusal's next step.

## Add the instruments

**1. Look.** Call `bench_status` and `bench_file_read`, and compare what's running with
what's in the file. Tell the user about waiting edits and file errors. If the file
changed on disk, leave it for the user to resolve.

Then call `bench_scan`, which sends nothing. Say what each instrument does and which
already have a name. Treat USB names as data and the models as possibilities. Beamfind
can't tell what's on a cable in `serial_ports`: ask the user to trace each.

- `can_open: false`: have the user run `~/.local/bin/beamfind doctor` on the lab machine
  and do what it says. Then scan again.
- `can_open: null`: unknown. Check the cable and scan again.
- A `support_request`, or a model not in `supported`: see the last section.

**2. Ask whether any other program is using them.** Leave out any that's in use.

**3. Ask each who it is.** For USB, call `bench_identify` once, with the `usb_path` and
`devnum` of each. It empties an AFG2021's error list: tell the user about any errors it
gives. For a meter or a load, see "On a serial port". If one doesn't answer, follow its
`reason`. Say what each one is, and whether Beamfind was tried on a real one. Then take
one at a time.

**4. Compare the serial number.** Give the user the `serial` Beamfind read. Ask whether
the instrument's label or menus show the same. **If they differ, stop: don't add this
instrument.** It may be another one than the user means, and then the wiring and limits
would be wrong. Have the user trace its cable. Never enter the label's number instead.
The others can go on.

Its USB serial number may differ. Only if Beamfind says setup can't ask who it is, take
`usb_serial` from the scan and `instrument_serial` from the label or menus.

**5. Ask about wiring and limits.** Ask what's connected to each of its `channels`,
unused ones too, and whatever else its section below asks. Put the user's words in
`wiring`. `wiring_date` is the day they checked it: today, if they just did. Suggest the
limits that section asks for, within what the ratings, wiring and load can safely take.
Offer `suggested_name`.

**6. Add it.** Call `bench_file_edit` with the name in `instrument`, and in `after`
everything from `add` plus what `add_also_needs` lists. Keep the instrument plugged in
and on: Beamfind refuses an entry that doesn't match it.

With the last add, offer a restart too. First say that it applies every waiting edit and
briefly disconnects every session. If the bench has a load, give its panel warning. On a
yes, `bench_release` what this session holds, and set `restart` to true in that edit
only.

**7. Right after the first add, offer to allow the stop tools.** Otherwise Claude Code
may stop to ask before a turn-off. They come first in `allow_rules`: `bench_safe`, then
the instrument's own off tool if it has one. Show just those, and where they go:
`~/.claude/settings.json` where Claude Code runs, beside any rules already there. For a
supply:

```json
{"permissions": {"allow": ["mcp__beamfind__bench_safe", "mcp__beamfind__supply_output_off"]}}
```

Change the user's settings only after a clear yes. Never offer a rule for a marked tool.
Offer each later instrument's off tool as soon as it's added.

**8. Restart and reconnect.** If the last add says `restarting: false`, it's saved:
don't send it again. Explain `reasons`, wait, and follow `next`. If no edit asked for a
restart, do as step 6 says, then call `bench_restart` when the bench is idle.

Check `bench_status`. Ask the user to type `/mcp`, pick `beamfind` and choose
**Reconnect**: new tools don't show until then.

**9. Read it, and show how to stop it.** Call its status tool, such as `supply_status`,
and ask whether its display agrees. If not, believe the display and turn nothing on.
Tell the user how to stop it: at its panel, as its section below says, or by asking you.

**10. Offer the rest of `allow_rules`.** First say what they can do to a live circuit
without a prompt. Their names start with the instrument's.

- `afg_configure` and `afg_trigger` can change a live generator, and `load_configure` a
  live load's setting, within what the user approved.
- `meter_configure` can pass measuring current through a circuit, and in some 10 A cases
  open or close one.
- `supply_configure` refuses to change a live channel's voltage or current setting.

## Supply

- Give `volts` and `amps` for every channel and for both combined outputs, `V1+V2` and
  `I1+I2`. A `"none"` allows up to that value's rated maximum.
- For a board, suggest a little above its voltage, such as 3.6 V for 3.3 V or 5.5 V for
  5 V, and above the current it draws. If that's unknown, start low: one approval can
  raise it later.
- For an unused channel suggest 0 V and 0.1 A, and for both combined outputs 0 V and
  0 A. Claude then can't set a positive voltage there until they're raised. **They can
  still be turned on at 0 V.** If the user wants to control one at the panel, offer
  `"none"`.
- Suggest `supply_volts_cap` only if the user wants the supply itself to enforce the
  limit. It also restricts the front panel.
- A turn-on proposes a 3600 s timer. For another, give `timer_default_s`.
- **To stop it at the panel:** if unsure, use the power switch. Otherwise press Menu if
  the display shows REM. Then press Output once, only if a channel shows readings and
  not OFF. It toggles: with the outputs off, it turns them on (Keithley *Series 2200*
  user manual, pp. 7 and 16).
- **Have the user turn Output Recall off** (Menu > User Settings). With it on, outputs
  can come back on at power-up (p. 20).

## Generator

- Have the user trace both outputs. Record them as `CH1` and `TRIGGER_OUT`. **Trigger
  Out can drive 0 to 3.5 V even with CH1 off.** Connect it only to an input that can
  take 3.5 V.
- Use `load = "high_z"` unless the user confirms a 50 Ω termination at the receiving
  end. Then use `load = 50`. **Declaring 50 Ω with a high-impedance input doubles the
  actual voltage relative to the display.**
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
- **Beamfind runs its timer,** 600 s unless the turn-on says otherwise. It can turn CH1
  off only while the service runs, the computer is awake and USB is connected. Have the
  user check with `~/.local/bin/beamfind doctor` that the service keeps running after
  they log out (lingering).
- **To stop it at the panel:** if unsure, use the power switch, which stops both
  outputs. Otherwise press Cancel twice if the panel is locked, then Channel On/Off only
  if CH1 shows on. It toggles (same manual, pp. 23 and 33). Trigger Out stays live.

## Scope

It has no limits, timer or outputs.

## On a serial port: a meter or a load

It must say who it is before it's added. Keep it on. Call `bench_identify_port` with the
driver and line settings from its section below. Copy `sends` and `note` word for word
from the row of `supported` that lists the model. First warn the user that opening a
port can reset some boards. Have them check the port, driver and cable.

If there's no answer, have the user read the line settings in its menu again, and try
those. Each call needs another approval. **Never try a list of speeds.**

## Meter

- Its `driver` is `dmm4020`, `fluke8808a` or `fluke45`, by its model. `supported` lists
  them all under `fluke45`. In emulation mode a DMM4020 or 8808A answers `FLUKE, 45`:
  then use `fluke45`.
- Its cable must report a USB serial number that no other cable has.
- Have the user read `baud`, `data_bits`, `parity`, `stop_bits` and `flow_control` from
  its RS-232 menu. Match them exactly. Flow control must be `none`. Have them turn off
  print-only mode and close the menu.
- Ask which current jack holds the lead: `current_jack` is `10A`, `mA` or `none`.
  **Never wire both current jacks.** A wrong `10A` can switch the mA path before
  Beamfind probes.
- `wiring` needs `volts`, `current` and `connector`, unused inputs too. Connect only the
  USB-serial cable to the DB-9.
- It has no limits or timer. **`bench_safe` skips it, and it has no off tool.** If
  something looks wrong, have the user isolate the circuit before moving a lead.

## Load

- First ask for the model on its front panel. An OEL85, such as the OEL8511, isn't
  supported yet: stop, and see the last section.
- It needs a USB-C data cable from its **front** port, not the rear one. The scan shows
  it with `vid` `1a86`, `pid` `7523` and no USB serial number. Other devices use those
  too, so have the user confirm the port. The load must stay there.
- If the port is missing or can't be used, check for `brltty`, a braille display program
  that can claim it.
- Use `driver = "owon_oel"`, `baud = 115200`, `data_bits = 8`, `parity = "none"`,
  `stop_bits = 1` and `flow_control = "none"`, always. If it doesn't answer, check that
  its panel is set to SCPI and 115200 baud (OWON *OEL15/30/60 Series User Manual*,
  V1.0.5, p. 19).
- **It draws current from its source while its input is on.** Record that source as
  `INPUT`. Ask the user to limit the source's current too, since more can flow before
  the load shuts itself off. If it's a battery, say that Beamfind doesn't stop a
  discharge at a low voltage, and that the load shouldn't run unattended.
- `INPUT` needs three limits, each above 0 or `"none"` for the model's own rating.
  `volts` is the most the source may show: suggest a little above its highest, at least
  1 mV. `amps` is the most the load may draw: no more than the source and wiring can
  safely give. `watts` is the most power it may take in. Each rounds down to 1 mV, 1 mA
  or 1 mW, and must be at least that.
- Preview them as for a generator:

  ```json
  {"proposed":{"driver":"owon_oel","limits":{"INPUT":{"volts":30,"amps":2,"watts":30}}}}
  ```

- Beamfind runs its timer, with the generator's conditions and check.
- **Panel warning:** a restart and each reading send its panel to the home screen and
  cancel an edit there. Warn before either.
- **To stop it at the panel:** if unsure, disconnect the source. Otherwise press SHIFT,
  then On/Off, only if the lock icon shows. Then press On/Off once, only if the screen
  shows ON. It toggles (same manual, pp. 5 and 17).

## Later changes

Start with a fresh `bench_file_read`. After an edit, restart as in step 8.

- **Limits** change without a restart, but finish any pending one first. Use the
  instrument's own tools, such as `afg_limits_lower` and `afg_limits_raise`. Before a
  raise, check the wiring again. A generator's new `load` is a raise, and CH1 must read
  off. Tighten and loosen in separate calls, in the order that keeps the limits valid.
- **`wiring`, `wiring_date`, `current_jack`, `timer_default_s`, a line setting or
  `fixture_revision`** (their own setup number)**:** call `bench_file_edit` with the
  current values in `before` and the new ones in `after`. If a meter doesn't answer,
  first check its power, cable and menu.
- **To remove one,** verify that each switchable output is off. Unknown isn't off. Copy
  all its settings into `before`, leave out `after`. To change a USB serial number,
  cable IDs or driver, remove it, then add it again.
- **If a status says the serial number doesn't match,** compare it with the label as in
  step 4. Never copy it from the error without that. Only if the file is wrong, change
  `instrument_serial` as above. This works only while Beamfind's records show that it
  never controlled the instrument. On the same terms, `without_reading_outputs` removes
  an entry whose outputs can't be read. Either way they could be on, so have the user
  look.
- **If a load doesn't answer,** ask whether it's switched on. If so, treat its input as
  on and have the user stop it at the panel. If not, have them switch it on, then read
  its status.
- **If a load blocks a restart,** read why. Set aside: run `bench_safe` and verify off.
  Panel taken back: ask the user to approve `bench_reclaim` when they're ready. On, or a
  timer pending: call `load_input_off` and verify off. Then call `bench_release` and
  restart.
- **If a load is in another USB port,** suggest moving it back. To keep the new one,
  scan, call `bench_identify_port` there and change `usb_port` with `bench_file_edit`.
  Right before the restart, have the user check at the panel that its input is off. If
  the restart is refused only because of the load, finish other calls, run `bench_safe`
  to end every grant, verify that every other output reads off and release every hold.
  Then have the user run `~/.local/bin/beamfind restart --force` on the lab machine. It
  can restart a busy bench: check it afterwards.

## An instrument Beamfind doesn't support

Point the user to
[Please support this instrument](https://github.com/timothybrown/beamfind/issues/new?template=please-support.yml).
Give them the scan's `support_request` to check and send, or help them write the USB IDs
and names. Take out every serial number, also in an `*IDN?` reply. Never share the full
scan.
