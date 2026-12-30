# Writing a Beamfind driver

This guide is for the agent that writes a driver and the person who checks it at the bench. Both
start with the [safety model](guide/safety.md#the-safety-model) and
[bench safety rules](guide/safety.md#bench-safety-rules).

**A driver has full control of its instrument.** It's trusted code that runs inside the service, and
it can reach the other instruments too. **Don't turn anything on with a new driver before the
[checks at the bench](#the-checks-at-the-bench).** Its first turn-on is one of them.

**On every path, before the first step:**

- **The agent** writes code and uses simulators only. It never touches a real instrument.
- **The person** reviews the driver, runs every live probe and check, edits the bench file, restarts the
  service and answers every prompt ([section 11](#11-leave-hardware-and-approvals-to-the-person-at-the-bench)).

## Which pages to read

This page is for every driver. The rest is in the folder [`drivers/`](drivers), and you need only some of it.

**First the page for your kind of instrument:**

| Kind | Its class | Its page |
|---|---|---|
| Power supply with a switch for each output, or one that always turns all of them on and off | `SeparateSwitchSupply` | [supply](drivers/supply.md) |
| Power supply with one main switch that lights every enabled output | `MainSwitchSupply` | [supply](drivers/supply.md), and [outputs](drivers/outputs.md) |
| Oscilloscope | `CountingScope`, `UncountedScope` or `AnalogScope` | [scope](drivers/scope.md) |
| Multimeter | `Multimeter` | [meter](drivers/meter.md) |
| Frequency counter | `Counter` | [meter](drivers/meter.md) |
| Function generator | `GeneratorDriver` | [generator](drivers/generator.md) |
| Electronic load | `LoadDriver` | [load](drivers/load.md) |
| Relay switch | `SwitchDriver` | [switch](drivers/switch.md) |
| Anything else | a class of your own | [outputs](drivers/outputs.md), if it has any |

**Then those that fit your case.** A new model in a family we support needs none of them, or only the last:

| Page | Read it |
|---|---|
| [A new family](drivers/family.md) | for every new family, also a private one: the hooks, the tools, the catalog and the simulator |
| [Links](drivers/links.md) | if the instrument isn't on plain USB: a serial line, a network, an adapter, or a USB link that needs pauses or can't take long reads. Also if one `*IDN?` isn't all that identifies it, if your driver has an `identify` or a transport of its own, or if another driver lists the same USB IDs |
| [From the manual](drivers/from-manual.md) | if nobody on the project has the instrument, and to confirm a model from a bench report |

## Which path is yours?

- **Your model is missing from [INSTRUMENTS.md](INSTRUMENTS.md), but its family is there:**
  [a new model in a family we support](#a-new-model-in-a-family-we-support).
- **You want a driver for yourself, and don't mean to share it:**
  [a private driver, just for you](#a-private-driver-just-for-you).
- **Others could use it too:** [a new family to contribute](#a-new-family-to-contribute).

The instrument has to connect over USB through Linux's `usbtmc` driver, over a serial port, over a network port
of its own that speaks VXI-11, [behind a network adapter](drivers/links.md#reach-an-instrument-behind-a-network-adapter)
or behind [an AR488](drivers/links.md#say-which-links-lead-to-it), if it has no outputs.
One with outputs can use a network only if its equipment class says `over_network = True`, as those for
generators and for supplies with a switch for each output do. For loads, generators, scopes, meters, relay
switches and supplies with a switch for each output, a shared equipment class holds most of the safety rules.
A supply with one main switch brings its own sequences, so it's a bigger job:
see [supply families](drivers/supply.md#supply-families).

### A new model in a family we support

Take this path only if the model speaks the family's commands **and** behaves the same: its replies,
setting steps, limits, shutoffs, remote mode and panel keys. If not, it's a new family.

- **The agent** compares the model's manual with the family's catalog and with what
  [its kind's page](#which-pages-to-read) says. Then it adds the
  model's row and the changes that go with it ([fill the model table](#fill-the-model-table)), with
  `bench_checked` empty, runs the family's tests and commits.
- **The person** reviews the commit, [deploys it](DEVELOPMENT.md#trying-a-change-on-the-bench), adds the
  instrument to the bench file and does the [checks at the bench](#the-checks-at-the-bench).
- **Before it's trusted,** the person's checks have to pass. Until then each connection shows the untested
  notice, **which doesn't block a turn-on.** Afterwards, add the firmware
  ([section 10](#10-keep-the-untested-notice-accurate)).

### A private driver, just for you

- **The agent** follows sections 1 to 5, 8, 10 and 11, and section 9 if the instrument has outputs. It writes
  the driver, its catalog and its index as [files of your own](drivers/family.md#files-for-a-private-driver). Build on the
  closest family's class, or on the equipment class. With a [simulator](#6-build-the-simulator), you can
  try the driver with no instrument.
- **The person** runs the agent's probe ([section 2](#2-check-the-instrument-before-designing-the-driver))
  and gives it the report. Then:
  1. Review the driver before Beamfind loads it. Even `--check` runs its code.
  2. Put the files in `~/.config/beamfind/instruments/` on the lab machine.
  3. Add the instrument to the bench file, with the driver's `model` name as `driver`. The files in
     [deploy/examples](deploy/examples) show the settings for each kind.
  4. Run `beamfindd --check --config ~/.config/beamfind/bench.toml`. It opens no instrument. See that it
     lists yours: a driver that isn't in the bench file isn't built, and its catalog isn't read.
  5. Restart Beamfind when the bench is idle, and do the [checks at the bench](#the-checks-at-the-bench).
- **Before it's trusted,** `--check` and the checks at the bench both have to pass. `--check` can't tell
  whether a command is right, a limit holds or a turn-off works. Only the bench can.

**One bad file in that folder stops the service from starting,** and every other instrument with it, so
run the check before each restart.

### A new family to contribute

- **The agent** follows all 13 steps, in order, with [the pages that belong to them](#which-pages-to-read), and works
  from the bench reports and the simulator.
  Use uv. Write each test first and see it fail before changing the code.
  [Its kind's page](#which-pages-to-read) names an example for each class.
- **The person** opens an issue before the work starts, runs the probe with the outputs off
  ([section 2](#2-check-the-instrument-before-designing-the-driver)), and does the
  [checks at the bench](#the-checks-at-the-bench).
- **Before it's trusted,** the bench has to verify the exact text of every query it sends, and the tests
  and the pull request have to meet sections [7](#7-test-the-driver-and-the-safety-checks) and
  [13](#13-submit-the-pull-request). Models nobody has checked keep the untested notice.

### The checks at the bench

A person does these checks at the instrument, asking Claude for each call and answering every prompt.
The [bench sheets](bench-sheets/README.md) go through most of them step by step, though not check 3, for the
families we support. For another family, check a sheet's values against the instrument first.

**If a check fails, or an output's state is unknown, treat the output as on.** Stop it at the panel,
isolate it from its circuit and see that it's off. Only then look for the cause. Don't go on to the
next check.

1. **Learn the panel's stop action** and how to tell that it worked. Many output keys toggle.
2. **With the outputs off and nothing connected,** compare the model, firmware and every reading with the
   instrument itself.
3. **Still with nothing connected, ask for a turn-on preview above a bench limit,** and see it refused. If
   the driver has no preview, ask for a setting above the limit. (A generator accepts such a setting while
   it's off, and refuses only the turn-on.) Approve nothing for this check.
4. **Turn on once,** at low limits and with a short timer, into something that can take the instrument's
   full output. Wire it with the power off and isolated. For a load, limit its source too. Stay within
   reach of the stop action. Compare the readings with the display.
5. **Let the timer run out,** and check at the instrument that the output is off.
6. **Turn on again and turn off** with the instrument's own tool, then once more with `bench_safe`. Check at
   the instrument each time.
7. **With the outputs off, unplug USB and plug it back in.** Check that Beamfind finds the instrument.

A scope or meter has no output to turn off, so only 2 and 7 apply. **They show that Beamfind identifies
and finds it, and no more.** Compare each reading you'll rely on with a known signal. For a meter, check
the leads before any call, and check each way into and out of current measurement, on a circuit that can
take being closed or opened.

## 1. Research the family

Use the programmer manual for the protocol and the user manual for the panel and wiring. Record
the title, revision and page for each fact. Write in your own words from the start. Keep a
separate list of questions for the bench.

- List the models, channel layouts, ratings and USB vendor and product IDs. Flag any inferred
  names or IDs.
- Sketch the command set. Separate sets from queries. Record exact headers, arguments, units,
  ranges, rounding, reply formats, terminators and timeouts. Include commands that answer even
  though their names have no question mark.
- Record the identity query and reply fields. Learn how to drain the error queue, recognize an
  empty queue and tell which reads clear state.
- Find out which commands work in local mode, how to enter and leave remote, how the user takes
  back the panel and how software can tell.
- Trace each way an output can go live, including enables, combined channels, triggers, setup
  recall and power cycles. List fixed outputs too. Find the limits, caps and timers, what resets
  them and how to verify them.
- Write down the physical stop action and how to tell whether it worked. Check for toggles. On the
  Keithley, pressing Output when everything is off can turn enabled channels on (Series 2200 user
  manual, pp. 7 and 16).

## 2. Check the instrument before designing the driver

If nobody has the instrument, skip this section and follow [A model from its manual](drivers/from-manual.md#a-model-from-its-manual).

Have a person at the bench check the wiring, identify the stop action and verify all switchable
outputs off. Keep them off throughout the probe. The person stops the service and socket first so
the probe has sole access. See [DEVELOPMENT.md](DEVELOPMENT.md#clocks-and-other-tools) for the service steps.

Match the USB IDs and USB serial to the intended device. Check the maker, model, instrument serial
and firmware in `*IDN?` before any settings change. Record the exact queries and replies,
including panel mode and any errors. Record line endings separately where they matter: line
replies drop a trailing LF (`src/beamfind/transports/usbtmc.py`). Check how control returns to the panel. Stop on
a mismatch or uncertain output state. Never assume a clear is safe after a missing reply.

`tools/probe_2230.py` talks only to a Keithley 2220 or 2230. For another family, write one for the person to
review and run, and wait for its report before you mark any query verified, `*IDN?` included. Read that
probe's docstring, and use its checks as examples. It never enables a channel, and `--dry-run` prints its
plan without opening a device.

It masks serials by default. Inspect the report and any logs before sharing. Blank every serial,
including the one inside the identity reply. Keep reports made with `--keep-serials` private.

## 3. Split the code by equipment class, family and model

Start in `src/beamfind/instruments/base.py`. Write one `Driver` subclass per family.
It can serve many instruments and models. Of [the pages for each class](#which-pages-to-read), you need only your own.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/driver-tree-dark.svg">
  <img alt="The tree of driver classes. Driver is at the root. Below it are the classes for supplies, oscilloscopes, meters, generators, loads and relay switches. Supplies split by how they switch their outputs, digital oscilloscopes by how they show that a record is new, and meters into multimeters and counters. At the ends are the families, each with its models and whether one was tried on a real bench." src="assets/driver-tree-light.svg">
</picture>

A family goes as far right as it can: whatever a class above it does already, it doesn't do again. The
connection isn't part of the tree, since each family names its transport.

The picture comes from the code. After you add a family or a class, draw it again with
`uv run python tools/driver_tree.py`. A new class also needs its words in that file's `CLASSES`.

### Reuse the equipment class

Subclass the class for your kind of instrument, as [its page](#which-pages-to-read) says. It owns the tools and their
sequencing, and the family supplies the operations they call. For a new class, put the shared tools and rules
in a `Driver` subclass decorated with `@equipment_class`, and leave `model` unset there.

### Add the family

Put the built-in module in `src/beamfind/instruments/`. The loader in
`src/beamfind/instruments/loader.py` discovers modules there, skipping `base`, `loader` and names
starting with `_`. Define the concrete class in that module. Choose a unique `model` for the bench
file's `driver` key and a `catalog_file` naming a JSON file in `catalogs/`. Set the notice fields
from step 10 even if no model has been checked yet.
For other names the bench file can use, declare a tuple of unique driver names in `aliases` on the family class.

### Fill the model table

Set `models` to a nonempty tuple with one `ModelRow` per instrument model. See `KEITHLEY_ROWS` and
`TEK_ROWS` in the family modules.

- Use the first two identity fields for `idn_maker` and `idn_model`. Each pair must be unique.
  Only the maker comparison ignores case.
- Give each row its USB product ID `pid` where applicable, otherwise `None`. Declare the driver's
  USB vendor ID `vid`. It can be `None` only when no row has a PID. Both IDs use four hex digits.
  `bench_scan` uses the IDs to list possible models without sending
  anything to the instrument. Only the identity check can confirm the model.
  If some of them have another vendor ID, put that pair in `other_ids`, as `("f4ec:1430",)`. It stands for every
  model of the table.
  For a device that's probably one of the family but isn't served, put its IDs in `named_ids`, with what
  `bench_scan` should say about it. It's never sent anything.
  If the maker doesn't publish the IDs of the family's other models, say so in `unlisted_ids`: setup adds it
  about a device with your `vid` that no driver lists.
- Set `name_seen` only for a name reported by a real instrument. Start `bench_checked` at `frozenset()`
  until you have evidence for that model.
- Set `from_manual=True` for a model whose commands you could only take from its manual. See
  [below](#a-model-from-its-manual).
- Subclass the row for model differences. `SupplyRow` adds `layout`. `ScopeModelRow` includes
  analog channel count, bandwidth and record lengths, and a `profile` if the model needs one.
- Override the row's `supported` to return `False` for a model that Beamfind only recognises. `bench_scan`
  leaves it out of the supported models.
- Override the row's `channel_names` with the model's channels, which `bench_identify` offers with it.
- Set the class's `bench_sheet` to the name of the [bench sheet](bench-sheets/README.md) that suits every
  model in the table, such as `"supply"`. `/mcp__beamfind__bench_test` gives it to Claude.

**When you add a model to a family Beamfind has,** change these with it:

- its table in [INSTRUMENTS.md](INSTRUMENTS.md);
- the models in `src/beamfind/guides/setup.md`, if it lists the family's. For a load it does, and setup
  turns away any model it doesn't name;
- the family's tests of its ratings and its notice, first. Some count the rows:
  `tests/instruments/test_owon_oel.py` expects 21;
- nothing for access to a new USBTMC product ID: `beamfind udev-rule` takes it from the driver's `models`.
  Anyone who has the instrument runs `beamfind doctor` after the update. A serial instrument has no `pid`:
  check the USB IDs of its cable or port, and that the service can open it.

### A model from its manual

A driver can be written for an instrument that nobody on the project owns. `from_manual=True` on its
row holds it to stricter rules until an instrument's firmware is in the row's `bench_checked`. Cite the manual for
every command, sets included. [The page on that](drivers/from-manual.md#a-model-from-its-manual) has all of it.

### Say which links lead to it

`reached_by` names them, from `src/beamfind/transports/open.py`, the usual one first. Every driver needs it. For USB
it's `(Usbtmc(),)`. [The other links](drivers/links.md#say-which-links-lead-to-it) are a serial line, an adapter
and a network port of the instrument's own.

### Declare the identity sequence

`identity_sequence` states everything the family sends to learn who an instrument is, so that setup can
ask one that isn't in the bench file yet. `IdentitySequence()` is one `*IDN?` and nothing else. That's right for most
families. A subclass doesn't take part with a sequence that it inherits, so declare it again.
[For the others](drivers/links.md#declare-the-identity-sequence) there's more to declare.

**Before writes on a new connection,** `identify(ctx)` reads `*IDN?`. Until that reply is accepted, the worker
refuses every other command, queries included. The exceptions are those in
[CLAUDE.md](CLAUDE.md#safety-rules-for-code) under "Identity before writes".

### Implement the hooks

Write synchronous hooks, and submit each sequence to the instrument's worker with the caller's authority. An
equipment class can own some hooks as its policy. [Implement the rest](drivers/family.md#implement-the-hooks).

After ambiguous I/O, send no more commands on that descriptor until cleared or reopened.

### Decide what turn-off must do

Set `output_bearing=True` if the instrument has outputs to switch off. The classes for generators, loads and supplies
with a switch for each output bring the turn-off with them. For a supply with one main switch and for a class of your
own, [you write it](drivers/outputs.md#decide-what-turn-off-must-do). What holds for all:

- **`bench_safe` bypasses leases, drain and quarantine.** Keep identity checks in place.
- **An unreadable channel or mode must never block a stop.** A refused turn-off must point to `bench_safe`.
- **Missing proof means `unknown`,** never off. Zero current proves nothing.
- **List fixed outputs** in `cannot_switch`.

## 4. Classify each tool and command form

Give each tool and each command form one effect: PASSIVE, CONFIGURE, ENERGIZE, DESTRUCTIVE or FORBIDDEN. Choose it
once, from what the operation can do. Never change it at run time.
[How to choose](drivers/family.md#4-classify-each-tool-and-command-form).

- **Claude Code prompts for each marked call,** and only ENERGIZE and DESTRUCTIVE tools are marked.
- **Before an energizing or destructive write,** re-read the facts it depends on in the same sequence, and refuse a
  mismatch. Then [call `ctx.commit`](drivers/outputs.md#commit-before-an-energizing-write), so the worker checks
  approval and syncs the intent.
- **A name that shipped unmarked must never become marked.** Give a tool that starts to energize a new name.

## 5. Write the catalog and verify the queries

Write `catalogs/<model>.json` by hand. Verify the exact text on the bench before allowing a query. A model from its
manual cites pages instead. Simulator replies never count as bench evidence. Build the search index from your own PDF,
or by hand if the manual has no extractable command index.
[The whole step](drivers/family.md#5-write-the-catalog-and-verify-the-queries), and
[what's never sent](drivers/family.md#commands-that-are-never-sent).

## 6. Build the simulator

Set the driver's `simulator` to a factory for a simulated instrument. Model what the bench showed. When a test needs an
answer the bench has yet to settle, guess the stricter way. For a driver from a manual, model what the manual says
instead. List each behavior in `tests/sim/assumptions/<family>.txt`.
[The whole step](drivers/family.md#6-build-the-simulator).

## 7. Test the driver and the safety checks

Use `tests/conftest.py`'s `unit_config` fixture, put `state_dir` under `tmp_path` and pass one
fake clock to the app. Use `short_socket_path` for Unix sockets. Tests must never open real
hardware or use real bench state.

- Run the equipment class's conformance suite first. [Its kind's page](#which-pages-to-read) says how.
- Add family tests for identity mismatches, unavailable channels, malformed replies and lost
  connections. For outputs, test a stop during a lease, drain and quarantine. Verify the commands
  sent and the reported states.
- `tools/safety_mutants.py` breaks one guard at a time in temporary copies. A test must catch each
  mutant with an assertion. A crash or import error does not count. The `MUTANTS` list is
  **append-only**. Add a mutant for a new guard, judged by a test that reaches it every
  time. See [The mutation check](DEVELOPMENT.md#the-mutation-check).
- The safety oracle and the property tests run on
  [the Keithley](drivers/supply.md#the-safety-oracle-and-the-property-test) and on
  [a scope](drivers/scope.md#a-scopes-tests).

**Some tests name each family:** `tests/test_instrument_wording.py`, `tests/catalog/test_index.py` and, for a serial
one, `tests/test_identify_port.py`. `tests/test_first_contact.py` has the cases for sequences that send more than one
`*IDN?`.

Set a test budget before you start, and keep to the tenets in [CLAUDE.md](CLAUDE.md#how-much-to-test). For a family
on a class that Beamfind has, 10 to 35 functions of its own have been enough, beside the class's checks:
identity and model rows, catalog facts, the simulator, and what this family does in its own way. For a hook or
tool of its own, cover the ordinary case, the refusal, the turn-off path and one fault of each kind. Add one
mutant for each safety-check rule.

Never weaken the oracle, property test or mutation check to make a test pass. Before submitting,
run [all four checks](DEVELOPMENT.md#checks) at full depth and read the results.

## 8. Check the complete driver class

Call `check_driver` on the family class in tests, and test invalid classes too. The loader checks every driver before
use. For family rules, define `check_class(cls)`. [The whole step](drivers/family.md#8-check-the-complete-driver-class).

## 9. Handle limits for families that have them

Generators, loads and supplies with separate switches get all of this from their class.
[The rest](drivers/outputs.md#9-handle-limits-for-families-that-have-them) is for a supply with one main switch, as the
Keithley, or for a class of your own.

## 10. Keep the untested notice accurate

For each accepted identity, the `untested(identity)` classmethod checks the parsed firmware
against that row's `bench_checked`. For an unchecked pair it builds a notice from `family_label`,
`checked_text` and `untested_sentence`. For a driver from the manual alone, `unsure` adds what we'd like to know
from a real one, after "We aren't sure yet". Check that the notice appears on the first delivered
result and stays visible in `bench_status` and the instrument's status on that connection. See
`test_notice_in_three_places_only` in `tests/scope/test_status.py` for an example, and
`tests/instruments/test_tek_mso2000_base.py` for a family's own notice tests. The instance hook
`connection_notes(identity)` adds first-result notes on each connection, such as Keithley's Output
Recall warning, even on checked instruments.

When a report arrives, compare its serial-blanked `*IDN?` and probe results with the maker, model
and layout in the table. Add or correct rows for different names or product IDs. For a new
PID, test discovery as in `tests/transports/test_discovery.py`.

Seeing the name establishes only `name_seen`. Add a version to `bench_checked` only after
bench verification. List every checked model and firmware combination in `checked_text`, or use
`None` if there are none. The two have to agree, so change them and the notice tests together.

### Confirm a model from a report

A model whose commands come from its manual (`from_manual`) is confirmed on one firmware by a
[bench sheet result](bench-sheets/README.md) for that model. Only "Every cited query was answered, with no error"
confirms it. [The six steps](drivers/from-manual.md#confirm-a-model-from-a-report).

## 11. Leave hardware and approvals to the person at the bench

The person checks the wiring, load, protection and stop action, runs live probes and verifies
turn-on, turn-off and recovery. They stay within reach of the stop action and read each approval
prompt.

An agent must never touch real hardware from a test, run a live probe, edit a bench file, restart
the service or answer an approval prompt. Chat never grants approval. Only Claude Code's prompt or
an applicable grant approved through that prompt can authorize energizing.

## 12. Check public content

Paraphrase manuals everywhere, tests and catalogs included, with values, units, ranges and conditions
exact and the page cited. Publish no personal details or real serials.
[CLAUDE.md](CLAUDE.md#hardware-and-content) has the whole rule, and what may appear verbatim.

## 13. Submit the pull request

- Link the issue you opened first (see [Contributing](CONTRIBUTING.md#contributing)).
- Include the output of all four checks and the probe report with serials blanked.
- List the catalog forms verified, the model and firmware and what remains refused.
- Include the `SIM_ASSUMPTIONS` entries and identify what still needs a bench check.
- Show the untested notice for unchecked models and firmware.
- Add the family to [INSTRUMENTS.md](INSTRUMENTS.md) under its class, with its models and what was bench-checked,
  and to `src/beamfind/guides/setup.md`. Give it a page in `guide/` and a [bench sheet](bench-sheets/README.md).
