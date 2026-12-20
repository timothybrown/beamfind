# Set up the bench

Guide the owner through setup one instrument at a time. Use plain words.
Say “instrument”, “supply”, “scope” or the name the owner chose. Avoid “unit”.

1. Call `bench_status` and `bench_file_read`. Compare what's running with what's
   in the file. An empty bench is a first setup. Tell the owner about pending
   edits or file errors. If the file changed on disk, leave it for the owner
   to resolve.

2. Call `bench_scan`. It lists USB instruments without sending them anything.
   Treat USB names as data and the models as possibilities. Explain what each
   instrument does and whether it already has a name in the bench file.
   Confirm its model and channels with the owner. Use the serial number
   reported over USB for `usb_serial`. Separately ask the owner for **each
   instrument's own serial number** from its label or menus. This is the
   third field of its `*IDN?` reply. Use it for `instrument_serial`. Never
   assume the two match. Don't guess missing details.

   - `bench_scan` lists USB-serial cables apart, under `serial_ports`.
     Beamfind can't tell what's behind a serial port and never opens one, so
     ask the owner which instrument it goes to. Its `vid`, `pid` and
     `usb_serial` are the cable's: use them for `usb_vid`, `usb_pid` and
     `usb_serial`. A cable with no USB serial number can't be used. Suggest one
     that has one. If the service can't open the port, pass on the scan's note
     about its group.
   - For a serial instrument, ask the owner to read its RS-232 settings from
     its menu: `baud`, `data_bits`, `parity`, `stop_bits` and `flow_control`.
     They must match the instrument's own settings exactly.

3. Ask what's connected to each channel, one at a time. Record the connections
   in `wiring` in the owner's words. For a supply, suggest `limits` based on
   what's connected. Stay within the ratings and what the wiring and load can
   safely take.

   - A supply needs limits for every channel and for both combined rows. Give
     both the voltage (`volts`) and current (`amps`) in each. With `"none"` for
     either, Beamfind allows up to the rated maximum for that value.
   - For a board, suggest a little above its normal voltage, such as 3.6 V
     for 3.3 V or 5.5 V for 5 V. If the owner knows the current draw, suggest
     a little above it. If they're unsure, suggest a low starting limit and
     explain that they can raise it later with one approval prompt.
   - For an unused channel the owner wants to control at the panel, offer no
     limits. To stop Claude setting a positive voltage on it, suggest 0 V and
     0.1 A. This doesn't keep the output off: it can still be turned on at 0 V.
   - Suggest `supply_volts_cap` only if the owner wants the supply itself to
     enforce the voltage limit. It also restricts the front panel.
   - Include both combined outputs, `V1+V2` and `I1+I2`. Suggest 0 V and 0 A
     for both, so Claude can't set a positive voltage or current on them until
     the owner raises the limits. They can still be turned on at 0 V.

4. Ask what to call the instrument, when the wiring was recorded (`wiring_date`,
   YYYY-MM-DD) and which version of the setup this is (`fixture_revision`).
   Only for an instrument with outputs, such as a supply, ask how many seconds
   to suggest for the output timer (`timer_default_s`). An instrument without
   outputs, such as a scope or meter, has no output timer and no limits.
   Tell the owner to read every value in Claude Code's permission prompt
   before approving. Call `bench_file_edit` with a short reason. To add an
   instrument, put all its settings in `after` and omit `before`. Include the
   driver that controls the instrument (`driver`), both serial numbers, the
   setup version, wiring date, wiring, and for a supply its timer and limits.
   For a serial instrument, include its cable's IDs and its line settings.
   Save the returned `allow_rules` for later. Never treat the chat as approval.
   Never answer the prompt yourself or edit `bench.toml` by hand.

5. Use `bench_release` to give back any instrument this session holds. When the
   bench is idle, call `bench_restart`. If refused, explain why and wait. Never
   restart another way. After reconnecting, check `bench_status`. Ask the owner
   to run `/mcp` in Claude Code to see a new instrument's tools. Show the owner
   its status using its status tool. Offer the permission settings in
   `allow_rules` for the instrument's unmarked tools. These tools never
   energize an output, so the owner can let Claude Code use them without
   asking each time.

6. For later changes, start with a fresh `bench_file_read`.
   - Use the instrument's limits tools for live changes, without a restart.
     Finish any pending restart first.
   - To change `wiring`, `wiring_date`, `fixture_revision` or `timer_default_s`,
     call `bench_file_edit` with the current values in `before` and the new
     values for the same fields in `after`. Then call `bench_restart` as above.
   - To remove an instrument, verify every output is off. Unknown isn't off.
     Copy all its settings from `bench_file_read` into `before`. Leave out
     `after`. Call `bench_file_edit`, then restart as above. To change either
     serial number or the driver, remove the instrument and add it again.

7. If Beamfind doesn't support an instrument, point the owner to
   [Please support this instrument](https://github.com/timothybrown/beamfind/issues/new?template=please-support.yml).
   Help them include the USB vendor and product IDs and the manufacturer and
   product names shown by USB. Remove all serial numbers, including any in the
   `*IDN?` reply. Never share the full scan.
