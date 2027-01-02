# A new family: its hooks, tools, catalog and simulator

**Read [the overview](../DRIVERS.md) first.** Every new family needs this page, also a private one. A new model in a
family that Beamfind has doesn't.

## Files for a private driver

A driver that isn't part of Beamfind goes in `~/.config/beamfind/instruments/`, beside the bench file. For
a meter called `my_meter`, use:

- **`my_meter.py`,** the driver. Give it a `model` name that no other driver has, and `models` of its own,
  with `bench_checked` empty and `checked_text = None`: a subclass otherwise inherits the bench
  checks of its family. The file's name has to be a valid Python name. Every `.py` file in the folder has to define a
  driver, unless its name starts with a dot.
- **`my_meter.json`,** the catalog. Set `catalog_file` to its name. Beamfind looks for it in its own
  `catalogs/` folder, so also override the classmethod `catalog_path` to return the path beside the
  driver.
- **`my_meter.index.json`,** the command index, which `command_search` reads. Its name comes from the
  catalog's.

The service needs access to an instrument on `usbtmc` that Beamfind didn't know before. Restart Beamfind so
that it loads the driver, then run `beamfind doctor`. The udev rule it gives covers the USB IDs of every
loaded driver, private ones too.

## Implement the hooks

Write synchronous hooks. An equipment class can own some hooks as its policy: a scope family
inherits `begin_write`, `snapshot` and the class's other policy methods unchanged, and
`check_class` refuses an override. It can't refuse one in a private class marked `@equipment_class`, so
such a class has to call the inherited method: without `DigitalScope.begin_write` and `before_write`, a
scope that the user took back would still be written to.
Implement the rest. Submit each sequence to the instrument's worker
with the caller's authority. Use `SequenceContext` for I/O (`src/beamfind/workers.py`) and the supplied `sleep` for
waits. Follow `Keithley2230._submit` or `DigitalScope.sequence_call`. Make a tool that needs approval
one sequence: the worker refuses one that hasn't begun 15 seconds after the call arrived, and a second
sequence would be refused too, with the first already done.

1. Check the configuration in `validate_unit(unit)`. Before writes on a new connection,
   `identify(ctx)` reads `*IDN?`. Until that reply is accepted, the worker refuses every other
   command, queries included. The exceptions are those in [CLAUDE.md](../CLAUDE.md#safety-rules-for-code)
   under "Identity before writes", such as the question that an old instrument has in its place, or a stop
   that sends its OFF first.
   `check_identity(reply)` checks the row, the configured
   `instrument_serial` and the firmware without I/O. The `parse_firmware(field)` classmethod
   accepts any nonempty fourth field by default. Tek extracts the version after `FV:`. Return a
   mismatch reason or `None` from the instance hook `row_problem(row)`. Keithley compares the
   row's channels with `self.layout`.
2. Put protective connection setup in `on_connect(ctx)`. Frame writes with
   `with self.write_sequence(ctx)`. Implement `begin_write(ctx, *, turning_off=False)` and
   `end_write(ctx)` for remote mode and cleanup. Cleanup must handle partial entry. It is skipped
   on a closed or poisoned transport. If the panel has a `local_key` such as Menu, implement
   `hand_back(ctx)` too.
3. Use `snapshot(ctx)` for current state and `collect_errors(ctx)` for queued errors. If a restart
   has to wait for something else of the driver's own, name it in `busy_reasons(state)`, from cached
   state. For outputs, follow `Keithley2230._store`. The output summary in `bench_status` reads the cached
   `ctx.unit.snapshot["channels"][name]["live"]`.
4. After ambiguous I/O, send no more commands on that descriptor until cleared or reopened. The
   base `recover(ctx, error)` quarantines without I/O. Keep it until the bench establishes a safe
   recovery procedure. An override runs once the failed sequence is over, and returns the
   instrument's health. Raise `DeviceGone` for an instrument that has stopped answering, so it
   counts as absent and the next call opens a new connection. `LoadDriver.recover` is an example. For a
   driver with outputs and no recovery of its own, set `reopens_after_lost_reply = True`, as
   `SeparateSwitchSupply` does: nothing is then sent after a lost reply, a stop included, before the link
   is opened again and the identity checked.

`Driver` in `base.py` describes the hooks that seldom need an override: `attach`, `before_query`,
`before_direct`, `around_direct`, `direct_snapshot` and `observe_reply`, and the attributes `instrument_label`, `suggested_name`,
`idn_padding`, `wiring_keys`, `direct_sequence_s` and `quarantine_next_step`.

If a tool changes settings and gives readings taken with them, name it in `sets_and_reads`, so that Beamfind
keeps its result like a PASSIVE tool's. Meters do that for `measure` already.

Other programs see the instrument through [the door](../guide/door.md). Its class gives its `kind`. Say in
`display` what its own display is, if that differs from the class's, in three words: how it lights (`led`,
`lcd`, `vfd` or `crt`), what it can draw (`numeric`, `alpha`, `matrix` or `screen`) and its color. For example,
`vfd numeric green`. A result of your own shows its readings if it has `to_show`, as `ReadResult` does.

## 4. Classify each tool and command form

Choose the effect once, from what the operation can do. Never change it at run time. See
`src/beamfind/effects.py` and `src/beamfind/registry.py`.

| Effect | Use it for |
|---|---|
| PASSIVE | Read state or data. Connection setup may still install requested caps. |
| CONFIGURE | Change settings, including live generator changes within the session's cover, or turn outputs off. |
| ENERGIZE | Turn on, change a live supply output, approve a generator envelope or loosen protection. |
| DESTRUCTIVE | Overwrite saved settings, as with a supply setup save. |
| FORBIDDEN | Never send this form or offer a tool for it, for example panel lockout. |

Declare tools as async methods. Here is Keithley's status tool with a shorter docstring.

```python
@tool(name="status", title="Supply status", effect=Effect.PASSIVE)
async def status(self, call: CallContext, args: StatusArgs) -> SupplyStatus:
    """Read the master output and each channel's settings and measurements."""
    return await self._submit(call, "status", self._status, writes=False)
```

Use `ToolInput` for the arguments and nested input models to reject unknown keys. Return a
`ToolResult` subclass. The docstring describes the tool. Beamfind adds the instrument name, so `status`
can become `supply_status`.

Only ENERGIZE and DESTRUCTIVE tools get `_meta["anthropic/requiresUserInteraction"]` set to
`true`. Claude Code prompts for each marked call. Only PASSIVE tools get `readOnlyHint` set
to true. A PASSIVE tool that writes Beamfind's own store declares `read_only=False`, as the
scope setup snapshot does. On an output-bearing instrument, `bench_armed_call` can run a driver's
ENERGIZE tool under a matching grant by default. Set `armable=False` for prompt-only actions
such as raising limits.

**A name that shipped unmarked must never become marked.** Assume Claude Code may keep an older
tool list across a restart. Drivers that share a tool name such as `status` must agree on
whether it is marked, even if they control different kinds of instruments. Give a tool that
starts to energize a new name. Add the example bench's unmarked names to
`deploy/unmarked-tools.txt`, sorted, one per line. Keep old names.
`tests/test_server.py` checks the list against the example bench.

## 5. Write the catalog and verify the queries

Write `catalogs/<model>.json` by hand. Compare `catalogs/keithley2230.json` and
`catalogs/tek_mso2000.json` with `src/beamfind/catalog/model.py`. Set `model` to the driver's
name, `dialect` to `"scpi"` and `queries_require_verification` to `true`. The schema defaults that
flag to false. All shipped catalogs turn it on.

1. Start with `common.idn` for `*IDN?`. Give each entry a stable ID, the printed header, page,
   group, your description and the parser's `pattern`. Give each `set` and `query` form its own
   `wire`, effect and arguments. For a safety argument set `safety` to true and supply both `min`
   and `max`. Specify `reply`, `max_bytes` and `deadline_s` for replies. A read that clears
   state can be CONFIGURE, like Tek's internal `*ESR?` (programmer manual 077-0738-00, p. 2-147).
   For a number right behind its command, as in `VSET1:5.00`, end the set's `wire` in `:` and give its
   one argument `decimals`. It's always sent with that many, and one with more is refused, not rounded.
   A direct command has to be spelled the same way.
   A command can name a setting by a second word: `CH1 VOLts:0.1`, or `C1:OUTP LOAD,50`. Give each setting an
   entry with both words in its `pattern`, end the set's `wire` in that `:` or `,`, and give it one argument.
   For a number that needs more than six decimals, `places` says how many. For one that takes words too, such
   as `HZ` for High Z, `words` has them.
2. Verify the exact text on the bench before allowing a query. Record the date and firmware in the
   form's `verified_on_bench`. Omit that field for an unverified query so the worker refuses it.
   A set form that returns data must be internal and never ENERGIZE or DESTRUCTIVE; with
   verification on, it must also be verified. A [model from its manual](from-manual.md#a-model-from-its-manual) cites
   pages instead.
   Simulator replies never count as bench evidence.

   For a family with command profiles, use `verified_by_profile` in place of
   `verified_on_bench` on a form. Map each profile to the exact rendered query strings and
   each string to its bench record. For example, `RANGE1?` is verified on both meter profiles,
   `RANGE2?` only on `dmm4020`. Search can
   show a form with just one verified spelling. The worker checks the actual spelling against the
   identified profile at send time.
3. Use `ctx.query` for lines, `ctx.query_bytes` for blocks or binary replies, `ctx.send` for
   ordinary sets and `ctx.request` for sets returning data. Pass entry IDs and arguments. Let
   `src/beamfind/catalog/scpi.py` render the catalog wire. Never forward a direct command as
   typed.
   Give the query that reads the instrument's own error list the ID `system.error`, or `events.all` as on
   the scope. A bench test's report finds errors by these two IDs, and would miss any under another.
4. Give `internal` a reason when only the worker or driver may send a form. Use `refused` for an
   entry or form nobody may send. Test the direct paths in `src/beamfind/command_tools.py`. A 2220
   must reject CH3 both before queuing (`check_parsed`) and before sending (`check_wire`).
   [What the instrument has and you never send](#commands-that-are-never-sent) needs less than an entry.
5. Declare each `refuse_when` predicate in the catalog and the driver's `predicates`. Read it in
   `live_predicates(ctx, parsed)` for direct sets. Every predicate on the form must read false.
   The base establishes none. Override `check_limits(ctx, parsed)` to enforce current limits. The
   base refuses every safety argument. For example, the Keithley driver must check both
   the channel's live state and its limits before a direct voltage change.

Review the forms with `uv run python tools/coverage.py catalogs/keithley2230.json`, substituting
your catalog. Build the separate search index from your own PDF with Poppler's `pdftotext`. An
index entry gives the header, group and page. It never authorizes a send. For a local copy of the
Tek manual, run

```sh
uv run python tools/build_index.py --layout tek2000 manual.pdf catalogs/tek_mso2000.index.json
```

The layouts are `k2200`, the default, `tek2000` and `tekafg`. Add one, with page fixtures, for a different manual format. Check
the headers against the manual before updating `<model>.headers.sha256` by hand. Follow
`tests/catalog/test_index.py` for the hash, count and `<model>.index-review.json` checks.

If the manual has no extractable command index, build the index by hand from its command
tables. Check every header, group and printed page against the rendered manual. Keep the
header hash, pin the count and record the sources, joins and discrepancies in the review
file, as `catalogs/fluke45.index-review.json` does.

### Commands that are never sent

Write the index first, with all of the instrument's commands. Then each command goes to one of four places:

| Which | Where | What Claude is told |
|---|---|---|
| What the driver or a direct command sends | An entry with its forms | What it does, its arguments and limits |
| What can turn something on, change it by itself, wipe something, lock the panel or replace the settings | An entry with `refused` and a description | Why not, what the command does, and which tool to use |
| Any other that needs a reason: network, calibration, files, licences | A list, once for each reason | Why not |
| The rest, such as display settings | Only the index | That it isn't catalogued, and its page |

Nothing outside the first row can be sent, so a forgotten command is a safe mistake. A reason keeps Claude
from looking for a way around, so give one wherever somebody might ask for the command. Say there what to do
instead.

A list stands among the entries, next to those it belongs with:

```json
{
  "refused": "never sent because it can cut the link. An interface is set at the panel",
  "commands": [
    ":LAN:DHCP[:STATe]", ":LAN:GATEway",
    {"[:SOURce[<n>]]:SYNC": ["SOURce<n>:SYNC", "[SOURce:]SYNC"]}
  ]
}
```

- **Name a command by its header exactly as the index has it,** with its leading colon and its `?`. Its page and
  group come from there. Both its set and its query are refused.
- **Give the patterns beside a header that isn't a pattern itself or has the wrong capitals,** as in the last
  line: an optional number takes two, and a digit in a word takes a placeholder, such as `RS<n>` for `RS232`.
  The letters have to be the header's. A header with a choice of words, such as `TRACe|DATA:COPY`, needs an
  entry of its own.
- **The catalog doesn't load** if a listed header isn't in the index, has an entry or is listed twice, if its
  patterns have other letters, or if one of them also matches the wire of a command that can be sent.
- **`command_search` finds a listed command** by its header, its group and, after all other hits, by the words of
  the reason. If people would look for it by another word, such as "generator" for `:SOURce`, put that word in the reason
  or give the command an entry.
- **Test each list by its refusals:** type one spelling of every command, as
  `tests/catalog/test_rigol_dp800_catalog.py` does.

### Keep instructions and notes short

- Put only what Claude needs before choosing a tool in `instructions_paragraph`.
  `tests/test_server.py` holds shipped drivers to 600 characters each. `src/beamfind/server.py`
  joins the paragraphs and rejects a bench reaching Claude Code's 4,096-character cutoff. Put
  procedures in tool descriptions.
- Optional catalog `notes` cover all direct commands on the model. Keep them within 300
  characters. `command_search` shows them once when a hit is in the catalog.
- Write `<unit>_set_live` in descriptions, reasons and notes. The tools substitute the configured
  instrument name. `tests/catalog/test_model.py` rejects hard-coded tool names, such as `supply_status`.

## 6. Build the simulator

For USBTMC, implement `SimDevice` from `src/beamfind/sim/kernel.py`. Set the driver's `simulator` to a factory
taking `(unit, state_file, kill_after, stall_after)`. The app uses it for `--simulate`. Give tests
the same device and make its identity match the test instrument. See `src/beamfind/sim/keithley2230.py`
and `src/beamfind/sim/tek_mso2000.py`.

For serial, implement `SimLineDevice` from `src/beamfind/sim/serial_port.py`. See
`SimDMM4020` in `src/beamfind/sim/fluke45.py`. The factory is the same, and gets `clock=` if it takes one.
The app keeps one simulated instrument, and on each open builds a fresh `SimSerialPort` and the link's own
transport around it, at the bench file's line settings. So the real framing, echoes and prompts are
exercised. `stream_line` in `line_framing` separates unsolicited readings from replies.
A device can also define `port_opened(now)`, which each new port calls once as it opens. Use it for
what an open changes, such as dropping bytes sent while no port was open.

Model what the bench showed. When a test needs an answer the bench has yet to settle, guess the
stricter way. For example, the simulated supply can stop answering until cleared. List each
behavior in `tests/sim/assumptions/<family>.txt` (`SIM_ASSUMPTIONS` in the code's comments), a
paragraph each, including failures, timing and panel changes. Say what is assumed and whether a
dated bench run settled it. Record messages and state transitions for tests to
inspect. For a driver from a manual, model what the manual says instead: each entry cites its page, and
says "Not yet settled on the bench" until a report settles it.

## 8. Check the complete driver class

Call `check_driver` on the family class in tests. The loader checks every driver before use and
`Driver.__init__` checks again. See `src/beamfind/instruments/base.py` for the checks on
attributes, rows, hook signatures, tools and their models. Each hook must be callable as `Driver`
or its equipment class declares it, so read its signature there. For a generator, a load or a supply with
separate switches, that's its `hooks.py`. If a mixin supplies hooks, list it before the equipment class. Leave `tool_specs`
and `write_sequence` to the base.

For family rules, define `check_class(cls)` as a `@classmethod`. Raise `TypeError` naming the
problem. Each layer's check runs, families first, then the framework and equipment classes. A
family cannot skip scope checks. Only inspect the class in `check_class`; don't change it.

Test invalid classes too. See `tests/instruments/test_base.py` and
`tests/scope/test_driver_layer.py`. To check a test configuration, run
`uv run beamfindd --check --config PATH`. This builds the app, including drivers, catalogs and
registry, without opening a device (`src/beamfind/daemon.py`). It runs each driver's code, so review a new
driver first.
