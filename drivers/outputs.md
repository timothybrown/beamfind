# Outputs: turning off, the commit, timers and limits

**Read [the overview](../DRIVERS.md) first.** You need this page for a supply with one main switch, and for a class
of your own with outputs. The classes for generators, loads and supplies with a switch for each output do this for
their families, and their pages say what's left.

## Decide what turn-off must do

Set `output_bearing=True` if the instrument has outputs to switch off. In
`src/beamfind/bench_tools.py`, `bench_safe` asks these drivers to stop all switchable outputs.
It bypasses leases, drain and quarantine. Keep identity checks in place.

- Implement `make_safe(ctx)` for a healthy instrument and `emergency_off(ctx)` for a quarantined or
  wedged instrument. The Keithley emergency path clears the transport, verifies identity itself and
  turns the master off without running connection setup first. Use `turning_off=True` for stop
  sequences.
- Both hooks return a `SafeReport`. Include `on`, `off` or `unknown` in `outputs` for each
  switchable output and the readings in `details`. List fixed outputs in `cannot_switch`. Missing proof
  means `unknown`. If the report omits an output named in the limits, `bench_safe` adds it as
  unknown. Keithley's `off_verdict` goes by the switches alone: the master off, or the channel's
  output off with its enable read. Zero current proves nothing, and voltage left on the terminals
  doesn't make an output on. Put that voltage in the report's `notes`, as Keithley's
  `_voltage_lines` does, and in the snapshot's `voltage_lines` for `bench_status`.
- Cover combined outputs too. If the Keithley pair might be joined, a stop targeting either member
  uses the master. An unreadable channel or mode must never block a stop. A refused turn-off must
  point to `bench_safe`. Set `ctx.unit.off_verified` only after verifying every switchable output off.
- Output-bearing drivers must also implement both write hooks, `snapshot`, `busy_reasons` and
  `collect_errors`. Keep the base `before_write` so it cannot block a stop. Keep
  `quarantine_exit="safe"`.
- Give the driver its own turn-off: a CONFIGURE tool named by `turn_off_suffix`, which is `output_off`
  unless you set it. A load's is `input_off`. `check_driver` refuses a driver with outputs that has
  none, or a marked one. The server and setup know the tool by that name. It must be `off` or end in
  `_off`: the bridge knows a turn-off by that, and passes it on however late, while any other call
  that has waited 15 seconds for the service is never sent. So a tool that needs approval can't have
  such a name.
- Run it with `own_stop`, which nothing refuses: it goes past leases, a restart and a fault, makes
  earlier calls on the instrument stale and finishes if its caller leaves. Pass it the names asked
  for, the outputs the instrument has and a function that turns off the ones it is given, or all of
  them for `None`. When `ctx.identity_delegated` is true, that function must clear the link and check
  the identity before it sends anything, as `emergency_off` does. If an output doesn't read off, note
  `stop_failed()`.
- Wrap a sequence that only takes energy away, such as disabling channels,
  in `ctx.taking_energy_away(...)`, naming the catalog entries of the switches it turns off. The
  worker refuses the other writes of a call once a stop has overtaken it, or a turn-off waits behind
  it.
- Implement `panel_stop()` to return the stop action at the panel. Every failed stop shows it, and
  `bench_safe` does when it
  can't reach the instrument.

## The hooks that only outputs need

For an instrument with outputs, implement `outputs_not_off(ctx)` so `bench_file_edit` can
remove it. Read each switchable output afresh and report any that are on or unknown.
**Store what you read as the unit's snapshot, as `snapshot` does.** The removal goes by it: an output
that reads on there is never removed, and one that reads unknown can be, if the user approves it.
See [how setup checks removals](../DEVELOPMENT.md#bench-file-edits).

If someone can turn an output on at the panel between calls, implement `idle_read()`. It returns
the sequence that reads the outputs afresh before a restart. That sequence returns the stored
snapshot, or `None` if it didn't read, for instance because a turn-off is waiting. A driver with
`idle_read` must also take `trust_off` in `busy_reasons(state, *, trust_off=True)`. When it's
false, neither a fresh read nor a continuous hold backs the snapshot, so report an output stored
as off as unknown.

The snapshot goes when the instrument can't be reached. Without more, a driver with outputs then
keeps the bench busy. To let a restart go ahead, do both of these:

- Give `ctx.unit.read_outputs({name: "on" | "off" | "unknown"})` each fresh reading of an output as
  you store it. A reading of on counts at once. A reading of off counts when the call ends, unless
  you have reported that output unknown by then, so report one whose reply is in doubt as unknown.
  Report a reading of on that you don't store too. A commit that can energize counts as on by itself.
- While `state.unreachable`, leave the outputs and the health out of `busy_reasons`. Keep the timer's
  reasons.

The idle check then refuses for each output in `state.maybe_on`, and otherwise says that the
instrument's outputs are unknown.

## Commit before an energizing write

Before an energizing or destructive write, re-read the facts it depends on in the same sequence.
Refuse a mismatch. Call `ctx.commit(effect, detail, values, timer_s=...)` before the write so the
worker checks approval and syncs the intent. For a generator, `values` maps each channel to
its envelope as a `LevelRange`. For a supply, map each affected output to a `ChannelLimit`.
For each quantity use the larger of the requested value and what the supply will hold.
See step 9 for the limits gate.

## Share what the output classes share

Use these modules for a new class with outputs, as the generator and load classes do.

- **`src/beamfind/output/readings.py`** keeps what each output last read, on the instrument's
  `UnitState`. Pass `store` the fresh readings after every read, with `whole=True` if one that isn't
  among them is no longer known, and always on the first read after someone may have used the panel.
  `not_off` and `not_idle` answer the checks before a removal and a restart.
- **`src/beamfind/output/switched.py`** reads outputs, switches them off and tries again by the service
  timer. Generators and a scope's own generator are on its `SwitchedOutputs`. A family names its outputs
  and says how to read one and how to send its OFF.
- **`src/beamfind/output/approved.py`** frames a turn-on, or a live change that asks first. Open
  `ApprovedChange` around the write sequence, make every check, then plan the timer on every output
  that the call turns on or changes while it's on, which can be more than it named. Its `commit`
  takes that plan, the rest of the intent and the final values of each of those outputs, and starts
  the timer. Ask `stop_line` right before each ON or live write, and don't send it if there's an
  answer. Give `outcome` the result: `failed` only if nothing went live, since it drops the timer of
  every output in the plan, and `unknown` if some did. Keep a `cover` for each output whose live
  changes the call approved and that reads on with nothing against it, such as a tripped shutoff.
- **`src/beamfind/output/put_back.py`** keeps what a turn-on changed of the instrument's own settings
  for one run, such as its shutoffs. **Leave nothing behind:** read what was there first, give it to the
  turn-on's intent as `changes` and to the book, and set it back in `put_changes_back` once the output
  reads off. `changes_due` says whether anything may go back now, and the worker asks it behind each
  call. `read_journal` fills the book again after a restart.
- **`src/beamfind/service_timer.py`** turns an output off at a deadline, retries until it reads off
  and restores pending timers after a restart. Return `TimerHooks` from `service_timer()`, with
  `new_book` and `turn_off`. `turn_off` is the timer's own turn-off. Send each OFF alone inside
  `with sending():`, then return the reading that follows. An off reading without that mark counts as
  unknown. When `emergency` is true, clear the link and identify the instrument first. Every other
  turn-off takes `before_off(channel)` just before OFF. After a reading of off it calls `verified_off`
  with that mark, then `write_end_record`. Add `clean_stop` if the output mustn't outlast the service.
  It runs on the worker as the service stops, tries to turn off every channel with a timer pending and
  returns whether there was one. The load and the supply with separate switches have one. The generator's
  only goes on with a stop that somebody asked for and that hasn't read off, so any other output of it
  stays on unless its timer comes due first.
- **`src/beamfind/cover.py`** holds a session's approval for live changes. The class defines the
  envelope, records a cover when an approved turn-on reads on, and ends it on any reading that
  isn't on, a failed read or the start of a turn-off. The shared code then checks for a reconnect,
  `bench_safe`, the deadline and the grant's end.
- **`src/beamfind/limit_changes.py`** holds the steps of every limits change, in `lower_limits` and
  `raise_limits`: giving way to a turn-off, the approval gate, the bench file and the journal. The
  class supplies its wording, its checks of the instrument, before a raise's commit too, and whether
  a raise ends the grants.

## 9. Handle limits for families that have them

**Generators, loads and supplies with separate switches get all of this from their class.** The rest of this
section is for a supply with one main switch, as the Keithley, or for a class of your own. For a new class, use the steps in
`src/beamfind/limit_changes.py` ([what the output classes share](#share-what-the-output-classes-share)), not
the Keithley's `SupplyLimitsTools`. The examples below use supply limits. For the signed range and load rules, see
[Generator families](generator.md#generator-families).

### Declaring a class's limits

1. Set `limits_model` to a `LimitsModel` from `src/beamfind/limits.py`. Give each `LimitField` a
   kind. A smaller ceiling or larger floor tightens protection. For either, `"none"` is loosest.
   Enabling a cap tightens protection. A fixed field stays fixed unless it opts into
   `change_is_raise=True`, as the generator's load does. Use `needs_numeric` for cap dependencies and `cross_check` across fields.
2. List only supported cap names in `caps`. Keithley restricts `SUPPLY_LIMITS` to
   `supply_volts_cap` and rejects `supply_amps_cap` even when false. An omitted supported cap
   defaults to false in the file. A true voltage cap needs numeric volts. Every row needs `volts`
   and `amps`. The combined rows `V1+V2` and `I1+I2` take no caps.
   The separate high-voltage confirmation line, `high_voltage_v`, defaults to 30 V.
3. In `validate_unit`, check the layout and call `_read_policy(unit, channel)` for each row. Raise
   `ConfigError` naming the invalid field. Have `check_policy(channel, policy)` return a reason
   for an unsupported channel or a bound above its rating, or `None` on success. Use the same
   checks at load and for proposed changes.
4. Implement `resolve(channel, policy)` to return a numeric `ChannelLimit`. Substitute ratings for
   `"none"` in volts and amps. Read `policy(channel)` and `ceilings(channel)` afresh each time. A
   cache could bypass a lower. Use `limit_notices()` for standing warnings about missing limits
   and their ratings. All of this must work before the first connection, except a load's `resolve`,
   which needs the model identified.
5. Follow `SupplyLimitsTools` in `src/beamfind/instruments/_supply_limits.py`. For a lower, use
   `parse_partial`, compare complete policies with `classify` and validate the merged result. For
   a raise, use `parse_complete` on `before` and `after` for **every** row, including supported
   cap flags and `high_voltage_v`. Compare loaded values. Refuse mixed directions and unchanged
   requests.

Run both tools on the instrument's worker. Follow `_limits_sequence` for write framing. Changes to a
physical channel's volts, amps or cap use a write sequence. A physical row's high-voltage line
alone needs no setpoint check. For a changed combined row in use, check the state and setpoints on
the channel controlling the pair. Defer member cap work while paired.

- `limits_lower` is CONFIGURE and unmarked. For affected independent outputs, read the state and
  both setpoints. Refuse unknown state or setpoints that are unreadable or too high. Record the
  change with `ctx.record_change`, and finish it with `ctx.record_outcome` in a `finally` with
  the real outcome. Publish the limits, revoke grants exceeding them, then check
  requested caps and report what was verified. Keep tighter active caps.
- Declare `limits_raise` as ENERGIZE with `armable=False`. Use
  `ctx.commit_limits(before, after, detail, recheck=recheck)` before applying it. The prompt-only
  gate compares the old policy with the one in force and checks proposed limits against ratings.
  After the intent syncs, `recheck` reads identity and policy again, plus relevant mode, output
  states, setpoints and caps.
- Write caps only on channels verified off. Loosen an active managed cap only if it is at or above
  the old voltage limit at the supply's resolution. Follow `_raised_cap_move` in
  `src/beamfind/instruments/keithley2230.py` for rounding and tolerance. Keep and report a tighter
  cap whoever set it.

### The bench-file writer

For changes through the running service, use `BenchFile` in `src/beamfind/benchfile.py`. Follow
`_prepare_limits` in the supply tools and `App.commit_bench` in `src/beamfind/app.py`.

1. Call `app.check_writable_bench()`. Use `BenchFile.prepare` and edit just the requested fields
   with `set_limits` or `set_wiring`, which keeps comments and TOML table style. In `allowed`, compare the
   whole result with the expected change to the configuration in memory.
2. Journal the candidate's before and after hashes in the intent. Call
   `app.commit_bench(unit, replace(candidate, check_cancelled=ctx.check_cancelled), op_id)`, so a
   cancelled call stops just before replacement. The writer checks the file again, keeps a copy of the
   old one and then replaces it. Its module docstring has the steps.
3. `App.swap_unit` publishes changes in replacement order. Preserve `Driver.replace_unit`'s
   identity, channel and validation checks. A failure during commit after replacement freezes
   normal writes across the service until restart. Keep reads, turn-offs and panel hand-backs
   available. Check `bench_status` for the notice and unfinished operations. A failed call can
   leave the new file in force.

Take the writer lock from the worker. Never wait for a worker or re-enter the writer in a callback
under that lock. Keep file reads, writes and syncs outside the journal lock, lease lock and every
worker's commit barrier so turn-offs can proceed.
