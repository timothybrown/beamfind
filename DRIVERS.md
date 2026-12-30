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

## Which path is yours?

- **Your model is missing from [INSTRUMENTS.md](INSTRUMENTS.md), but its family is there:**
  [a new model in a family we support](#a-new-model-in-a-family-we-support).
- **You want a driver for yourself, and don't mean to share it:**
  [a private driver, just for you](#a-private-driver-just-for-you).
- **Others could use it too:** [a new family to contribute](#a-new-family-to-contribute).

The instrument has to connect over USB through Linux's `usbtmc` driver, over a serial port, over a network port
of its own that speaks VXI-11, or [behind a network adapter](#reach-an-instrument-behind-a-network-adapter).
One with outputs can use a network only if its equipment class says `over_network = True`, as those for
generators and for supplies with a switch for each output do. For loads, generators, scopes, meters, relay
switches and supplies with a switch for each output, a shared equipment class holds most of the safety rules.
A supply with one main switch brings its own sequences, so it's a bigger job:
see [supply families](#supply-families).

### A new model in a family we support

Take this path only if the model speaks the family's commands **and** behaves the same: its replies,
setting steps, limits, shutoffs, remote mode and panel keys. If not, it's a new family.

- **The agent** compares the model's manual with the family's catalog and with what
  [section 3](#3-split-the-code-by-equipment-class-family-and-model) says about its kind. Then it adds the
  model's row and the changes that go with it ([fill the model table](#fill-the-model-table)), with
  `bench_checked` empty, runs the family's tests and commits.
- **The person** reviews the commit, [deploys it](DEVELOPMENT.md#trying-a-change-on-the-bench), adds the
  instrument to the bench file and does the [checks at the bench](#the-checks-at-the-bench).
- **Before it's trusted,** the person's checks have to pass. Until then each connection shows the untested
  notice, **which doesn't block a turn-on.** Afterwards, add the firmware
  ([section 10](#10-keep-the-untested-notice-accurate)).

### A private driver, just for you

- **The agent** follows sections 1 to 5, 8, 10 and 11, and section 9 if the instrument has outputs. It writes
  the driver, its catalog and its index as [files of your own](#files-for-a-private-driver). Build on the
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

- **The agent** follows this whole guide, in order, and works from the bench reports and the simulator.
  Use uv. Write each test first and see it fail before changing the code.
  [Section 3](#add-the-family) names an example for each class.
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

If nobody has the instrument, skip this section and follow [A model from its manual](#a-model-from-its-manual).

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
It can serve many instruments and models. Of the parts for each class below, you need only your own.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/driver-tree-dark.svg">
  <img alt="The tree of driver classes. Driver is at the root. Below it are the classes for supplies, oscilloscopes, meters, generators, loads and relay switches. Supplies split by how they switch their outputs, digital oscilloscopes by how they show that a record is new, and meters into multimeters and counters. At the ends are the families, each with its models and whether one was tried on a real bench." src="assets/driver-tree-light.svg">
</picture>

A family goes as far right as it can: whatever a class above it does already, it doesn't do again. The
connection isn't part of the tree, since each family names its transport.

The picture comes from the code. After you add a family or a class, draw it again with
`uv run python tools/driver_tree.py`. A new class also needs its words in that file's `CLASSES`.

### Reuse the equipment class

Subclass the class for your kind of instrument, as the sections below say. It owns the tools and their
sequencing, and the family supplies the operations they call. For a new class, put the shared tools and rules
in a `Driver` subclass decorated with `@equipment_class`, and leave `model` unset there.

### Add the family

Put the built-in module in `src/beamfind/instruments/`. The loader in
`src/beamfind/instruments/loader.py` discovers modules there, skipping `base`, `loader` and names
starting with `_`. Define the concrete class in that module. Choose a unique `model` for the bench
file's `driver` key and a `catalog_file` naming a JSON file in `catalogs/`. Set the notice fields
from step 10 even if no model has been checked yet.
For other names the bench file can use, declare a tuple of unique driver names in `aliases` on the family class.

The families in `src/beamfind/instruments/`, by class. Each one's `model` is its file's name.

| Class | Families | What they're an example of |
|---|---|---|
| `MainSwitchSupply` | `keithley2230.py` | Its own sequences, remote mode, output checks and protection |
| `SeparateSwitchSupply` | `rigol_dp800.py` | The plain case |
| | `hp66xx.py` | Behind a network adapter |
| | `hp_e3631a.py` | One switch for all outputs (`one_switch`), an output with negative volts, and two links: behind a network adapter, or a serial line where it's known by its cable and may have to be put in remote first |
| | `korad_ka.py` | A serial line, and known by its cable (`known_by_its_cable`): a stop sends its OFF before it asks who's there |
| | `siglent_spd.py` | A USB link that keeps pauses, and an output that nothing can read: a stop of all others sends that one its OFF too |
| | `owon_spe.py` | A serial line that ends each answer with a line feed. It gives a serial number, so it's asked who it is once on each connection |
| `CountingScope` | `tek_mso2000.py` | On `TekScope` (`_tek_scope.py`), which has what Tektronix's scopes speak alike |
| | `tek_tds.py`, `tek_tds2000.py` | Behind a network adapter, and over USB. Both are on `TekTDSScope` (`_tek_tds.py`): records that say what they are, bitmaps as pictures and setups that go back setting by setting |
| `UncountedScope` | `rigol_ds1000z.py`, `rigol_dho800.py` | On `RigolScope` (`_rigol_scope.py`), which has most of both. Each file has a second driver, with `_s` at the end of its name, for the models with a generator. It's a `GeneratorScope` too (`scope/with_generator.py`), which reads the generator and switches it off |
| | `siglent_sds.py`, `siglent_sds1000xe.py` | They give the scope's own samples, not the points of the screen |
| `AnalogScope` | `tek_2400.py` | No recording |
| `Multimeter` | `fluke45.py` | A serial line with prompts, and a command profile picked from the identified `MeterModelRow` |
| | see [meter families](#meter-families) | |
| `Counter` | `hp5335a.py` | Behind a network adapter |
| `GeneratorDriver` | `tek_afg.py`, `tek_afg3000.py` | One channel. The second is a subclass of the first, from its manuals |
| | `siglent_sdg.py`, `rigol_dg1000z.py` | Two channels, on `TwoChannelGenerator` (`_two_channels.py`) |
| `LoadDriver` | `owon_oel.py` | A transport of its own |
| | `bk_8500.py`, `itech_it8500.py` | On `FramedLoad` (in `bk_8500.py`): frames of 26 bytes, `X6A?` in place of `*IDN?`, and limits at which the load only holds |
| `SwitchDriver` | `hp3488a.py` | See [relay switches](#relay-switches) |

### Files for a private driver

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

### Scope families

Every digital scope is a `DigitalScope` (`src/beamfind/scope/driver.py`): the status and screenshot tools, the
frame of a change of settings, the lease's rules, and how a recording's channels are kept. Its `capabilities`, a
`ScopeCapabilities`, say what the family has, field by field in that class's docstring. Implement every required
hook. Leave the digital hooks raising `Unsupported` for a family with no digital lines, and override
`level_channel`, `require_probe_ratio` and `scale_for_offset` only if yours differs. `check_class` checks the
class, and each type's its own. Pick what to subclass:

- **`CountingScope`** (`src/beamfind/scope/counting.py`) if the scope has an acquisition counter that a new
  recording restarts. Its capture code (`src/beamfind/scope/capture.py`) reads the counter on every poll,
  since that's its proof that a recording is new. It has the capture, arm, fetch and setup tools, so the
  family needs their hooks too. Its configure tool (`src/beamfind/scope/configure.py`) offers what the
  Tektronix scopes take, as far as the family's `capabilities` have it.
- **`UncountedScope`** (`src/beamfind/scope/uncounted.py`) if it has none. It has the capture, arm and fetch
  tools, but no setups. Before a new recording it forces one and compares the two: the result says `new` if they
  differ, else `not known`. A read of the screen says that the age and the trigger of what's there aren't known.
  Its channels can be in amps or watts, and inverted. Settings are read back in place of being checked first, so
  the family only gives the ratios that a probe can have (`probe_ratios`, or with `any_ratio` the lowest and the
  highest). Its own hooks are `status_word`, `says_stopped`, `channel_details`, `scope_details`, `single` and
  `force`. Set `codes_per_div`, and for a scope that gives its own samples `points_are`, `bytes_a_point` and
  `most_points`. `rolls_by_itself`, `stopped_keeps_its_time` and `auto_reads_as_a_number` are for scopes that do
  so. `waveform_read` raises `Turned` if the numbers that scale the points changed while they
  were read. **Never make up a count:** one that isn't the
  scope's own satisfies every check, and an old recording passes as a new one.
- **`AnalogScope`** (`src/beamfind/scope/analog.py`) if it gives no recording. It isn't a `DigitalScope`, and has
  the status, read, measure, cursors, configure and setup tools. Its hooks are its abstract methods and the
  `setup_text` of `SetupScope` (`src/beamfind/scope/kept.py`), which keeps every scope's setups.
- **`DigitalScope`** itself if neither fits. The family then has no capture, and declares a configure tool with
  arguments of its own, which runs through `_configure`.

**A type with recordings needs `channel_on`, `waveform_read`, `to_waveform` and `sample_meaning`.** The last says
at which codes a sample is clipped, the values' unit, and whether the scope inverted the channel. Nothing there has
a default, since a wrong guess gives wrong data without an error. `capture_info` and `capture_window` read a recording's scaling under the names `XZERO`,
`XINCR`, `YMULT`, `YOFF` and `YZERO` in its preamble, and its samples as signed. For a scope that sends
unsigned bytes, take 128 off each sample, off `YOFF` and off both clipping codes. A channel that
wouldn't read back with the numbers it has in the capture isn't kept.

**Four hooks of `CountingScope` are for a scope that isn't like the Tektronix MSO2000.** Leave out what yours
doesn't need:

- `zero_count` if a record can be over before the first look at the count, which is then the same as before. It sets
  the count to 0 with a write that changes nothing, such as a channel's position as it was just read. The class
  calls it with the scope stopped and every other setting made, waits until the count reads 0, and then starts. It
  also takes from it that other settings leave the count as it is. So it compares the settings before and after a
  recording, and warns when it reads one from the screen. Then `may_be_placeholder` has to recognize a channel that
  was turned on after the recording.
- `end_single` if a Single leaves a setting behind that changes what the panel's keys do.
- `check_single` to refuse a recording before anything is written, if the scope wouldn't make it in one
  acquisition, or in the average's count of them. Go by the channels that will be on, and say how to get around it.
- `record_place` if a record is longer than the screen, or the scope says where in it the trigger is.

**A scope behind a network adapter** has `quarantine_exit = "safe"` and `no_class_requests = None`, since there's
no USB link to protect or to reset. Its bus is others' too, so Beamfind asks nothing between the arm and the fetch.
The result then only says that the trigger came between the two, and that nobody watched the panel meanwhile.

### Meter families

Every meter is a `MeterDriver` (`src/beamfind/meter/driver.py`): no outputs, a `MeterModelRow` for each
model, naming its `profile`, and at least a `status` and a `read` tool, both PASSIVE. Subclass **`Multimeter`**, or
**`Counter`** for a frequency counter. A `Multimeter` also has `measure`, CONFIGURE: it sets the meter, checks that,
and takes new readings, all in one sequence. Its functions, units and ranges are those of `FunctionWord` and
`UnitWord` (`src/beamfind/meter/types.py`), with a range as a number or `"auto"`. The family brings its own tools and `read_sample`, which `take_readings`
(`src/beamfind/meter/readings.py`) calls for you. Run the tools through `_passive` and `_submit`. If you override
`validate_unit`, call `super().validate_unit(unit)` first: it refuses `limits`.

**Measuring current is an ordinary setting** (CONFIGURE), like volts. A `Multimeter` has two things for it:

- If the bench file has to say where the current lead is, declare `current_jacks`, the words that its
  `current_jack` may say.
- Send each setting inside `noting_current(ctx, involved)`, where `involved` says whether the meter is in current
  before it or after. The call then says that it may have opened the circuit. For direct commands return the same
  from `around_direct`.

`fluke45.py` is the example, with what its tools take and give in `_fluke45_types.py`. By the range of a reading it
also shows which jack has the lead.

`src/beamfind/instruments/keysight34461a.py` is for a meter that speaks SCPI. A range in current also
chooses one of its two jacks (`_range_steps`), and `_note_jack` says if the bench file's lead is in another one.
The `_guard` of its base `ScpiMultimeter` (`_scpi_meter.py`) asks for the function right before each setting and
each measurement, and sends neither if it can't read it. `hp34401a.py` is on the same base. `siglent_sdm.py` shares more with the 34461A's
(`TruevoltLike`), and shows how models with ranges and speeds of their own go into the rows of one driver.
`keithley2000.py` is for a meter that measures all the time by itself: its `_fresh` throws away what may be older
than the call, and its settings have fields of their own (`settings_type`).

`src/beamfind/instruments/hp3456a.py` is the smallest `Multimeter`. Its `read` only listens, and says that
the readings have no unit. Its `measure` orders each reading with all its settings, and gives `take_readings` its
own `read_sample` for that. `hp5335a.py`, a counter, does the same. `hp3478a.py` is for a meter that tells all its
settings in one answer: each reading counts only if that answer is the same right after it, and so it has its unit. `keithley197.py` and `keithley195.py`
share `_keithley_x.py`: a status word in the place of `*IDN?`, strings of codes that `X` runs, and an order that
the status word after it has to confirm. The 195A measures current only with an option, so its driver sends that
function first and alone, and reads it back.

A meter on a serial cable also needs what [Find a serial instrument](#find-a-serial-instrument) says.

### Relay switches

Subclass `SwitchDriver` from `src/beamfind/switch/driver.py`. The class owns the four tools and the order: read
what's on a common, open all of it, read again, close. It has no outputs and no limits, but is asked who it is at each
call (`asked_each_call`), and its bench-file entry has `parts` (`takes_parts`). Give each model a `SwitchModelRow`
with its catalog profile. Follow `HP3488A` in `src/beamfind/instruments/hp3488a.py`.

The family says which relays share a common (`part_problem`, `fit`), how one is read and moved (`contact`, `close`,
`open`, `open_cards`), what the switch says of itself and its cards (`survey`), what it complains of (`trouble`), and
what its display takes (`message_problem`, `show`).

### Generator families

Subclass `GeneratorDriver` from `src/beamfind/generator/driver.py`. The class owns all twelve
tools, their effects and sequences, including the approval checks, live write order, turn-offs,
service timer and recovery. `GeneratorDriver.check_class` checks the family hooks, rejects
overrides of shared methods such as `make_safe` and requires `output_bearing=True`,
`quarantine_exit="safe"` and `GENERATOR_LIMITS`.

Follow `TekAFGFamily` in `src/beamfind/instruments/tek_afg.py`. Supply the catalog, identity
fields, `parse_firmware`, `reached_by`, `simulator` and `instructions_paragraph`. Use
`GeneratorModelRow` in `generator/levels.py` for each model. Give the channel names,
source resistance, open-circuit peak, load range and voltage resolution.
Models with the same channels must have the same source resistance, peak, load range and resolution, since
the bench file's limits are judged before the model is known. From then on the identified row counts.
Specialize `load_problem`, `minimum_amplitude`, `displayed_levels`
and `readback_errors` for the model's display and rounding. Verify that the settled peaks of
every supported mode fit the class's [peak calculation](guide/generator.md#using-the-generator).

For two channels, subclass `TwoChannelGenerator` (`_two_channels.py`) and give each model a `TwoChannelRow`. It
has the ranges, the order of settings, reading back, and what goes for a sweep, bursts and FM. The family gives
its words and the lists of what it takes, what can change only while the output is off and what can go past the
levels, as `SiglentSDG` and `RigolDG1000Z` do.

Implement the synchronous `GeneratorHooks` in `generator/hooks.py`. Keep command spellings,
reply formats and recovery procedures in the family and its transport. For example,
`TekAFGTransport` resynchronizes the link on open and clear, and
`reached_by = (Usbtmc(TekAFGTransport),)` uses it for the instrument, setup and simulation alike. The AFG panel stays local during USB control.
`enter_write` and `leave_write` both record that state.

| What the class needs | What the family supplies |
|---|---|
| Fresh state | `read_settings` returns normalized values and `None` for unread fields. `external_inputs` identifies external or unknown sources. `read_limits` reports the instrument's own limits. |
| Display and settings | `set_load` and `set_vpp` restore the display. `check_setting` validates and normalizes a value. `setting_order` orders coupled controls while preserving independent level writes. `write_setting` sends one setting and names others it may move. `setting_matches` checks the rounded result. |
| Settings with rules of their own | Override `frequency_ceiling` for a shape whose highest frequency, as the bench showed it, is below the catalog's bound: configure, `set_live` and its preview then refuse a request past it before any write. Override `range_problem` for a model from its manual, whose ranges can depend on other settings: nobody has seen it refuse a value outside them. Override `live_problem` for a change that's only for an output that's off, and `first_end` if only the high or only the low level can go out first when both change. Set `waveform_first` if each waveform has values of its own, and override `comes_first` if something else brings such values too, as a sweep that comes on. Set the model row's `may_change` to what an approved range really lets change, override its `may_change_now` if that depends on the settings, and `names_modes` if the approval should say where a sweep goes and how bursts come. |
| Reading back | Override `display_error` to say how far a level as read can lie from the one the generator holds, from its display's rounding alone. Override `moved_since` to name settings that read back as asked right after they went out and differ later: a note while the output is off, and the end of the call while it's on. |
| Output state and switching | `read_output` returns on, off or unknown. `output_entry` and `output_state` identify and decode output queries, with the channel that was asked about. The class also calls `read_output` before a restart. If that interrupts your family's panel, say so in its guide page, as [the load's](guide/load.md#the-loads-panel) does. `send_on` requires a commit. `send_off` only sends the stop. The class verifies it, and sends it once more to an output that still reads on. Set `off_gap_s` if an instrument can lose one channel's OFF behind another's. Set `settle_s` if its output can give the signal from before a setting for a while: a turn-on then waits that long, reads everything after it and sends no more settings. Override `unknown_because` where an answer leaves it open whether an output is off, as with one that a signal from outside can gate: the status and a stop's result then say why, and how to end it. Override `send_trigger` for a manual trigger. |
| What goes with a change | Override `goes_along` for a setting that has to go out with others though nobody asked for it, such as where a burst waits as it comes on. It's only for a channel that's off. It goes out, reads back and shows like the rest. |
| What the settings don't show | Override `peaks_unknown` if a mode or a waveform can go past the levels that the generator shows, and `coupling` if a change of one channel can reach another. The status and the previews say both, and nothing is set or turned on meanwhile. Override `unseen` if one firmware can't answer such a question: the peaks still count as known, and the status and each approval name what couldn't be read. Override `rests` for what a live output does beside its levels, such as standing still between two bursts, or passing a frequency where it may jump: each approval and the turn-on's result say it. Set `approval_caveat` for what only the user can know about a live output. |
| Panel and connection | `panel_locked`, `release_panel` and `power_on` handle the lock and read the startup setting. Set `locks_panel = False` if no command locks the panel. `enter_write` and `leave_write` handle remote mode. `read_errors` drains and classifies errors. `panel_stop` gives the physical stop action. |
| Fixed outputs | `fixed_outputs` describes signals Beamfind cannot switch, including their wiring. Override `always_live` for shorter approval notes. Keep these signals out of the switchable channel list. |
| Direct commands | Implement `check_parsed`, `check_wire`, `live_predicates` and `check_limits`. Require all switchable outputs to read off before a direct setting. Enforce restrictions on argument values at the send point too. |

For writable waveform memory, inherit `WaveformHooks` alongside `GeneratorDriver`.
Set `waveform_codes` and `waveform_length`, the bounds for a sample and for a cycle.
`selected_waveforms` includes active modulators and returns `None` for uncertain selection.
Validate the whole cycle in `encode_waveform` before `prepare_waveform` and `upload_waveform`.
Use `ctx.send_block` for an internal binary setter. Check protection with `slot_locked` and
copy with `save_waveform` only after the class commits the overwrite.

**Signed limits and grants.** The class resolves `low` and `high` at the declared `load` to
a `LevelRange`. Each `"none"` uses the corresponding rated endpoint rounded inward to the
model's resolution. `format_range` in `generator/levels.py` writes the same signed voltages
and load everywhere, for example `CH1 −1 V to +1 V at High Z`. `limit_lines()` gives those
lines to setup, and `grant_notes(ranges)` gives what `bench_arm` has to show in `notes`, your
fixed outputs included.

A reading's displayed peak up to half a display step past a cover, limit or grant
counts as at the bound. Requested values and predicted level changes get no allowance.

The class passes the entire approved envelope per channel to `ctx.commit`. An armed call
must fit the grant and the limits, including each intermediate state it leaves. Its timer
must fit the grant's remaining time. The session's permission to make live changes within
that envelope is its cover, and the class ends it: see
[when it ends](guide/generator.md#change-a-live-signal). Tightening limits or
changing the load revokes grants covering the generator.
Changing the load requires a prompted raise with all channels verified off.

**Conformance.** Follow `tests/instruments/test_tek_afg.py`. Build an `Adapter` from
`tests/generator/conformance.py` with the family, simulator, transport, panel actions, wire
spellings, link fault controls and waveform helpers. Parametrize over `CHECKS` and await
`run_conformance(ADAPTER, tmp_path=tmp_path, only=check)`. The first channel starts off.
The fixture declares High Z while the AFG2021 simulator's panel starts at 50 Ω, on purpose.
It drives one channel, so `tests/instruments/test_siglent_sdg_class.py`
runs it on a two-channel family as if that had one. For both channels, `tests/two_channel_log.py`
writes what each was sent and answered in the words of the generator check,
`tests/generator_check.py`, which then judges every test. Keep tests of literal replies and
transport recovery in the family's own suite.

### Load families

Subclass `LoadDriver` from `src/beamfind/load/driver.py`. The class owns all seven tools, the
approval's checks and notes, the order of writes, the cover, every turn-off, the timer, the limits
and the panel rules. Each load has one input, `INPUT`. `LoadDriver.check_class` rejects overrides of the class's own methods and requires
`output_bearing=True`, `quarantine_exit="safe"`, `LOAD_LIMITS` and a `local_key`.

Follow `OwonOELFamily` in `src/beamfind/instruments/owon_oel.py`. Give each model a `LoadModelRow`
with its ratings, setting steps, resistance range and catalog profile. Leave a step or range `None`
if you don't know it. The class then refuses the settings that need it. Without the volts, amps and
watts steps, no turn-on works. In people's words, a load's trip level is its **shutoff setting**.
Set four facts from the bench:

- `trip_time`: how long the load can take to shut itself off, in words. People see it in the prompt.
- `off_lag_s`: how many seconds the input can go on reading on after a shutoff has stopped the
  current. When a turn-on or a live change sets a trip flag, the class waits up to that long for off.
- `trips_at_level`: a `frozenset` of the quantities (`volts`, `amps`, `watts`) that shut the load
  off at the setting itself. The notes say the others do so only above it.
- `cc_margin_steps`: how many steps a constant current setpoint stays under the current shutoff
  setting, at least 1.

`hooks.py` has a few more, whose defaults are the OWON's. **`holds` is the one to look up first:** the
quantities at which the load doesn't shut off but holds, and goes on drawing. The prompt then says so.
`amps_hold_in` has the modes in which its manual says that for amps. `limits_first` is for a load that takes
no setting above its own limits, so that a turn-on sends those first. `looks_last` is for one where only the
input's reply shows that the panel was taken back, so that a turn-on reads the input once more right before it
goes out. `answers_late` is for one whose old answer can come late enough to pass for a new one: a stop that saw
one then runs once more. `call_s` is how long a status or a change may take in all.
`src/beamfind/instruments/bk_8500.py` sets them all, from a manual.

Implement the synchronous hooks in `src/beamfind/load/hooks.py`. Optional are
`read_problem`, `unit_problem`, `limit_notices`, `check_query_reply` and those in the table's last row. Of these
only `set_shutoff` does any I/O. `reads_input`, `input_state`, `found_local`, `observe_protection`,
`read_messages`, `restarted` and `panel_stop` do none.

| What the class needs | What the family supplies |
|---|---|
| Identity | `read_identity` returns the `*IDN?` reply. `read_problem` says why a model it can identify can't be driven. `unit_problem` returns why it can't use a bench file entry, such as other line settings, or `None`. |
| The input | `read_input` asks once and returns the reply, or `None` if no reply counts. Keep a reply that means local for `found_local`, and raise only for a broken link. `input_state` reads the reply as on, off or unknown. `reads_input(entry_id)` says whether that catalog entry reads the input. `send_off` and `send_on` each send one command. `send_on` refuses without a commit. |
| Remote and panel | `enter_remote` and `leave_remote` each send one command. `found_local` recognizes the reply that a load gives while its panel has control. `panel_stop` gives the physical stop, even before the model is known. |
| Settings | `read_mode` and `set_mode`, `read_setpoint` and `set_setpoint`, `read_levels` and `set_level`. `check_set` runs after a mode or setpoint is read back, and once after all three shutoff settings are. It raises if the load refused a setting. |
| What blocks a turn-on | `read_short`, `read_remote_sense` and `read_test_program`. |
| Measurements and shutoffs | `read_measurements` returns volts, amps, watts and the three trip flags together. The class refuses a turn-on unless all three read clear, and tells people to switch the load off and on. `observe_protection` records flags and levels seen in other replies. |
| Unasked messages | `read_messages` puts them in words and says whether any of them could be a reply. `restarted` says whether a restart was seen since the last call. Report each one once: a stale one would hide a later takeover. |
| Direct commands | `check_parsed` and `check_wire` refuse unsupported values. `check_wire` runs on every send. Allow the shutoff settings only while `energizing` is `"levels"` and the turn-on only while it's `"input"`. Always allow the turn-off. `check_query_reply` refuses a reply that only means the panel has control. |
| What only some loads have | `why_unknown` says why a reply about the input is neither on nor off, and what to do. `beside` returns the readings and trip flags in that same reply. `set_shutoff` sends what else the load needs to shut off or hold at its settings, and `shutoff_problem` says what of that isn't as a turn-on sets it. `own_limit` gives the load's own setting that caps a setpoint, `off_by` how far a reading can be off, and `amps_doubt` what the prompt says that nobody knows of the shutoff at these amps. |

An unread value is `None` or unknown, never a default. Keep a shutoff setting that reads 0 as 0, since
it may mean no protection. A setter only sends. The class reads back every setting.

**Limits.** The bench file gives `volts`, `amps` and `watts` for `INPUT`, each above 0 or `"none"`
for the model's rating. The rating is known only once the load is identified, so `resolve` raises
until then. A turn-off never reads the limits. The class writes the shutoff settings only after a
turn-on's commit, with the input off, and never above the limits. Lowering a limit with the input on
needs all three to read inside the new limits.

**Conformance.** Follow `tests/instruments/test_owon_oel.py`. Build an `Adapter` from
`tests/load/conformance.py` with the family, its simulator, its bench file entry, the wire text of
each command, sample replies and the panel and fault actions. Parametrize over `CHECKS` and await
`run_conformance(ADAPTER, tmp_path=tmp_path, only=check)`. The entry must be named `load`, with
limits of 30 V, 2 A and `"none"` for watts. The simulated load starts in local with its input off.
The turn-on checks connect a 5 V, 0.2 A source.

**What differs from the OEL1520 in the model's own numbers,** such as ratings, ranges, steps and starting
settings, goes into the `Adapter`'s `numbers`, as in `tests/instruments/test_bk_8500.py`. The step for amps has
to be 0.001, and the ratings for volts and amps above those limits. The simulator also needs
`port_opened(now)` for these tests, even if the method does nothing.

The load check, `tests/load_check.py`, judges each of these tests. It knows the OWON's commands, so another make
needs a log that writes what went over the line in those words, as `tests/bk_log.py` does.

Keep tests of literal replies, the transport and the model rows in the family's own suite.

### Supply families

Every supply is a `SupplyDriver` (`src/beamfind/supply/base.py`). It has no sequence of its own. Its
`check_class` holds each family to the same eight tools and effects, and to the fields of
`SUPPLY_LIMITS`. A supply with one main switch may leave out a cap it lacks. One of the separate type
keeps both, and says which of them it can't set and why. Subclass one of the two types, by how the
outputs are switched:

| | `SeparateSwitchSupply` (`supply/driver.py`) | `MainSwitchSupply` (`supply/main_switch.py`) |
|---|---|---|
| **On is** | what the output's own switch reads | the output's live state, which needs the main switch and its enable both on |
| **An ON lights** | the outputs named, each of which reads off | every enabled output, so the call must name them all |
| **It is sent** | once for each, with nothing asked in between | once, with every output off before it |
| **An OFF reaches** | the outputs named, then all of them if one doesn't read off or comes on again | the outputs named, by their own switches, or everything by the main switch, which it also uses when an output named is or may be joined to another. No second round |
| **The sequences** | the type's. A family gives the commands (`supply/hooks.py`), as `RigolDP800` does | the family's, as in `Keithley2230` |

What holds for both, whoever writes the sequence:

- **A stop asks as little as it can before its OFFs.** The separate type asks nothing. The Keithley
  obeys no OFF in local mode, so its stop first enters remote and proves it, trying twice. If it
  can't, no OFF goes out, and the call says so.
- **Off is what the switches read.** Voltage left on an output that's off is said beside it.
- **A lower ends grants:** all of them on a supply with separate switches, and on the Keithley those
  above the new limits.
- **They share** the limits (`supply/limits.py`), the high-voltage line, the words on leftover voltage
  and `Driver.own_stop`. The separate type also uses the modules in the next section, all but
  `cover.py`, and the Keithley `supply/combine.py` for its series and parallel outputs.

Don't set `instrument_label` in `SupplyDriver` or `MainSwitchSupply`: it would change what the
Keithley's reports call the instrument.

#### A supply with a switch for each output

Subclass `SeparateSwitchSupply` and follow `RigolDP800` in `src/beamfind/instruments/rigol_dp800.py`.
The class owns the eight tools, the order of everything they send, the approval's text, the timer and
every turn-off. Your family translates. It never decides whether something may go out.

`check_class` wants a `local_key` (the panel key that ends remote) or `keys_return` (below), over USB
`no_class_requests` with the reason, `words` (below), a `check_wire` of your own and `SupplyModelRow`
entries, and refuses an override of the class's own methods. Leave `limits_model` alone. A row without
`channels` is a model that Beamfind only recognises.

Implement the synchronous hooks in `src/beamfind/supply/hooks.py`. The last four rows have a
default, for a supply that says what it lacks, has nothing that restarts an output or can't say more.

| Hooks | What they do |
|---|---|
| `rated` | The ratings and steps of an output on the identified model, as a `Rated`, with the lowest amps it can be set to, and the step, the lowest level and the tolerance of each shutoff that has a level. No I/O |
| `connected` | What's read once per connection, such as the options. A full status calls it again |
| `read_output`, `send_off`, `send_on` | One switch each. If one query can say off while the output still gives power, ask what else tells: off means that each of them says off. `send_off` and `send_on` send the commands and ask nothing |
| `read_setpoints`, `write_setpoint`, `read_measured` | The settings, and what an output gives |
| `movers` | Each thing that could change an output by itself, such as tracking or a timer in the supply, and whether it's on, off or unknown |
| `read_error`, `release_panel` | One error from the supply's list, and the command that gives the panel back |
| `panel_stop`, `fixed_outputs` | How a person stops it, and what no turn-off reaches. No I/O |
| `read_trips`, `write_trip`, `clear_trip` | The supply's own shutoffs. One that can't be switched off reads as on. Clear one only by a command that leaves the output off |
| `restarters` | Those of the `movers` that can turn an output on again after an OFF |
| `refuses` | Why an output may not be set, or go on or up to these volts, beyond what the class checks, and what a person does then. For harm that this family's own shutoff can do, as `hp66xx.py`'s does to a battery |
| `why_unknown` | Why the last read of an output came out unknown, if the family can tell, and what a person does then. A refusal, a stop and the status show it. No I/O |

Say what holds for your family alone in these class attributes. A family that forgets one it needs
doesn't load:

| Attribute | What it says |
|---|---|
| `words` | A `SupplyWords`: how long an ON can take, how a second output follows, how a person raises a shutoff at the panel, why an output may stay off with no trip to show for it, and what a person stops it with |
| `keys_return` | On a supply with neither a key nor a command that ends remote: when its keys come back. It has no `local_key`, and its `release_panel` sends nothing |
| `no_level` | The shutoffs that can be read but have no level of their own, and why, as a `Lacking`. Their `Trip.level` is `None`. The bench file can't ask for them |
| `unreadable` | The shutoffs that Beamfind can neither set nor read, or that the supply hasn't got, and why. A status and a turn-on's prompt say so, and the bench file can't ask for them |
| `no_clear` | What a person does about a trip, if Beamfind sends no command that clears one. A trip then blocks a turn-on |
| `own_port` | What a turn-on's prompt says too, if the supply is reached by its own network port |
| `off_caveat` | What a turn-on's prompt and a stop that reads off say about the supply's word for off, if it needs a caveat |
| `trip_reads_on` | Whether the switch can go on reading on after a trip. The trip is then named before anything else, and in the status |

What a family has to keep to:

- **Every shutoff is read or named in `unreadable`.** One that `read_trips` leaves out otherwise counts
  as unread, and blocks a turn-on.
- **Unread is `None` or unknown.** For every reply of the wrong form, call `misread` with the command as
  it was sent. The link may be a reply behind, so a turn-on then stops, and a stop calls every output unknown.
- **One switch for several outputs** is `one_switch = True`. Then one `read_output` counts for all of them, a
  turn-on has to name them all and gives them to `send_on` in one call, and a stop of one stops them all.
- **`check_wire` is the last guard.** It sees every command. Refuse there what the model lacks, and
  everything that can energize unless `energizing` is true. Always let an OFF pass.
- **Every command names its output.** If one acts on whichever output is selected at the panel, as the
  DP800's timer query does, select the output, ask, and see that it's still selected.
- **A mover that you leave out is a way past the approval.** Look in the manual for tracking, coupled
  switches, timers, delays, sequences and trigger inputs.

**The checks.** Follow `tests/instruments/test_rigol_dp.py`. Build an `Adapter` from
`tests/supply/conformance.py`, parametrize over `CHECKS` and await
`run_conformance(ADAPTER, tmp_path=tmp_path, monkeypatch=monkeypatch, only=check)`. Every one of these
tests is also judged by the supply check, `tests/supply_check.py`. It holds the wire, the simulated
supply and the journal to the nine rules in its docstring, and never asks the driver. It knows the DP800's
commands, replies and simulator. A second family gives its ratings there, and in `TABLES` what it has in place
of another table. One with other commands or replies also needs a log, as below. `tests/supply/made_up.py` has
supplies that lack each of these things, and an `Adapter` for one of them. What a family lacks goes into the adapter's `lacks`, and those checks are skipped.

**A supply with one or two outputs isn't run through the conformance suite yet,** since most of its
checks name three. Nor is `hp_e3631a.py`, whose three outputs share one switch. For these two kinds, `korad_ka.py`,
`hp66xx.py`, `hp_e3631a.py`, `siglent_spd.py` and `owon_spe.py`, the supply check judges every
test and a random play over all tools instead, from a log that writes what went over the line down in
the check's words (`tests/korad_log.py`, `tests/hp66xx_log.py`, `tests/hp_e3631a_log.py`, `tests/spd_log.py`, `tests/spe_log.py`). They share a rig,
`supply_served` in `tests/instruments/korad_rig.py`.

### Share what the output classes share

Use these five modules for a new class with outputs, as the generator and load classes do.

- **`src/beamfind/output/readings.py`** keeps what each output last read, on the instrument's
  `UnitState`. Pass `store` the fresh readings after every read, with `whole=True` if one that isn't
  among them is no longer known, and always on the first read after someone may have used the panel.
  `not_off` and `not_idle` answer the checks before a removal and a restart.
- **`src/beamfind/output/approved.py`** frames a turn-on, or a live change that asks first. Open
  `ApprovedChange` around the write sequence, make every check, then plan the timer on every output
  that the call turns on or changes while it's on, which can be more than it named. Its `commit`
  takes that plan, the rest of the intent and the final values of each of those outputs, and starts
  the timer. Ask `stop_line` right before each ON or live write, and don't send it if there's an
  answer. Give `outcome` the result: `failed` only if nothing went live, since it drops the timer of
  every output in the plan, and `unknown` if some did. Keep a `cover` for each output whose live
  changes the call approved and that reads on with nothing against it, such as a tripped shutoff.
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
row holds it to stricter rules until an instrument's firmware is in the row's `bench_checked`
(`Identity.unconfirmed`). [The safety guide](guide/safety.md#an-instrument-that-nobody-has-confirmed)
says what they are for the person at the bench. It's a fact about a model, so a family can have
confirmed models beside it. For the driver they mean this:

- **Give the new model a catalog of its own.** A form in a shared one has a `verified_on_bench` record of
  the other model, and can't take the `verified_by_profile` record that confirming this one needs.
- **Cite the manual for every command, sets included,** in the form's `manual_by_profile`: for the row's
  `profile`, each text that may go out, such as `{"dp832": [":OUTPut? CH1", ":OUTPut? CH2"]}`. Name
  a query by its exact text, and a set by what comes before its arguments, with each infix filled:
  `OUTPut1` covers on and off. Nothing else goes out. A `verified_by_profile` record of the same
  profile counts too, but `verified_on_bench` names no profile, so it doesn't.
- **A list of texts takes its entry's `page`,** in the manual that the catalog's `guide` names once, such
  as `"guide": "DP800 PG"`. Write out a citation from another page or manual:
  `{"dp832": {":OUTPut? CH1": "DP800 PG p. 2-64"}}`. Profiles that have the same texts can share a list,
  as `"dp822, dp821"`.
- **Every command that a stop sends must be cited,** its error read too, or the stop fails in the middle.
  Run each kind of stop in the simulator.
- **The name in `*IDN?` is often a guess too.** Override `unlisted` if the manual gives another name than
  the row's, so that the refusal asks for the reply. `src/beamfind/instruments/tek_afg3000.py` does.
- **Declare these on the class,** or `check_driver` refuses it: a `profile` on the row,
  `identity_sequence = IdentitySequence()`, `no_class_requests` with the reason, for USBTMC, and `idle_read`
  if it has outputs. Leave `reauthorize_on_quarantine` false.
- **Open a plain `UsbtmcTransport`.** One of your own can't be barred from class requests, so nothing
  would open it. A family that resyncs its link as it opens, like the AFG2021's, can't take part: give the
  new model a small class of its own.
- **Beamfind doesn't call your `recover` or `emergency_off` for it.** After a lost reply the worker opens
  the connection again for a stop, checks the identity and then runs `make_safe`, your own turn-off or the
  timer's, with `ctx.identity_delegated` false. `ctx.set_aside` is true then. With outputs and
  `no_class_requests` or `reopens_after_lost_reply`, or on a network, that stays once the model is confirmed.
- **On such a connection every reply has to make sense,** or the stop reports each output as unknown: an
  output reads on or off, and `SYSTem:ERRor?` answers a number, a comma or space, then the message.
  Beamfind doesn't look at an error query of another name. No reading there ends a timer.
- **An output that never reads on or off leaves no way back after a lost reply.** Every stop then reports
  each output as unknown, a pending timer tries for good, and only `beamfind restart --force` helps. So a
  bench sheet reads each output on and off first.
- **One without outputs, such as a scope, is absent after a lost reply,** and its next call opens it again,
  with `*IDN?` first. A type's own work in the background, such as the watch on a scope's arm, must send
  nothing either: see `by_itself` in `src/beamfind/scope/watch.py`. If only a power cycle ends a hang, say so in
  `absent_next_step`: the usual text only asks whether the instrument is on and connected.
- **`on_connect` waits for somebody's first call.** Start-up only runs `idle_read`, so that must read the
  outputs and nothing else.
- **Write down what's there only because nobody has tried it,** in the same change: a list of the driver's own in
  `bench-sheets/untested/`, and a tag at every place that belongs to an entry. [How that works](bench-sheets/untested/README.md),
  with the lists of other drivers beside it.

**To confirm a model,** follow [section 10](#confirm-a-model-from-a-report). From then
on a query needs its bench record: a page in the manual doesn't count any more. So the service doesn't
start with a query that's cited for a confirmed model's profile and has no record there. It says which.
Nor does it start if a model that isn't from its manual has the same profile, or if a raw form is cited.

### Say which links lead to it

`reached_by` names them, from `src/beamfind/transports/open.py`, the usual one first. Every driver needs it, and
`check_driver` refuses one without:

| Link | For |
|---|---|
| `Usbtmc()` | USB, found by the driver's `vid`, the rows' `pid` and the entry's `usb_serial` |
| `Serial(LineTransport)` | a serial line with plain replies, through a USB-serial cable or the instrument's own USB port |
| `Serial()` | the same for the Fluke 45 family, which answers each line with a prompt |
| `Vxi11(behind_adapter=True)` | an instrument on a GPIB bus, behind a network adapter |
| `Ar488()` | an instrument alone behind an AR488, a GPIB adapter on USB. It has to say who it is, have no outputs and answer in single lines that end with the bus's end signal |
| `Vxi11()` | an instrument on a network port of its own that speaks VXI-11, found by the entry's `address` |

- **Give a transport of your own only if the wire isn't plain,** as `Usbtmc(TekAFGTransport)` and
  `Serial(OwonOELTransport)` do. The one that's named opens the instrument for the service, for setup and for the
  simulator, so there's nothing else to write.
  For one that loses what comes too soon after the message before, `Usbtmc(after_reply_s=0.1, after_set_s=0.3)` has the
  link wait that long behind a reply, and behind a message that gets none. After the transport's `hurry()` the next message
  waits only `after_reply_s`, whatever came before it. A stop may call `hurry()` only where a second OFF mends one that
  came too soon, as `korad_ka.py`. `siglent_spd.py` doesn't.
  For an instrument whose USB link breaks at a long read, say how much may be asked for at once:
  `Usbtmc(max_request=16_384)`. A longer reply is then read in parts.
  For one that can hold its GPIB bus after a read's time is over, `late_s` in `Vxi11` says how much longer to wait
  for the adapter's answer, as in `tek_2400.py`.
  With `no_class_requests` only the plain `UsbtmcTransport` goes, since Beamfind can't keep such a request from a transport it
  doesn't know.
- **If it's found in another way,** derive a link from `Usbtmc` or `Serial`, with a `to_unit` of its own for the
  entry in the bench file and a `to_node` for setup. Beamfind opens every instrument itself, so a driver with an
  `open_transport` or a `transport_to` of its own is refused.
- **With several links** the entry in the bench file picks one, by its fields: line settings mean a cable, `link` an
  adapter (with `usb_vid` an AR488), `address` alone the instrument's own network port, and otherwise it's USB. The driver keeps the rules of each. Beside a network link it needs an
  `identity_sequence`, and declares its own if setup is to ask through it. Over a network Beamfind asks only its question, once: an opening message, an error
  list or a second try in it is for the other link. A driver with USB can't have `again_if_silent`. With USB and a serial line the simulator needs the methods of both `SimDevice` and
  `SimLineDevice`, for whichever link an entry picks. `hp34401a.py` has a network link and a serial line: ask
  `kind_of(unit, type(self))` in `__init__` for what differs between them, such as whether the panel can be given back.
- **Say which link nobody has tried,** as `Vxi11(untried=True)`, until somebody's bench report shows that it works. A
  confirmed model on such a link shows a notice that says so, and keeps its rules. A driver with one link leaves it out:
  whoever confirms the model confirms the link.
- **On a plain serial line** a query's `reply` in the catalog says how its answer ends: `line` at a line feed,
  `count` after exactly `max_bytes` bytes and then silence, `quiet` by silence alone. `line_framing` has the line
  end that you send, `after_reply_s`, `after_set_s` and `quiet_s`. Before a stop, call the transport's `hurry()`, which
  shortens the wait, also behind stray bytes. No form there can have a `block` or `binary` reply, and none on any
  other link `count` or `quiet`.
  **For one that may not answer before it's in remote,** `IdentitySequence(again_if_silent=True, remote="…")` names
  the catalog entry that puts it there. It goes out after a silent `*IDN?` in a call that somebody made. With
  `known_by_its_cable` a stop may also send it in front of its OFF.
  **The link can't tell a stray byte from a one-byte answer.** So never take an output for off on one such answer:
  ask twice, and something else besides.

### Find a serial instrument

A driver with only a serial link leaves `vid` and every row's `pid` at `None`. The cable has its own `usb_vid`,
`usb_pid` and `usb_serial` in the bench file. On each open, `src/beamfind/transports/discovery.py` looks for its
`ttyUSB*` or `ttyACM*` node by them, and refuses more than one match. The link opens it at the entry's line
settings, with the family's `line_framing`. Set `fixed_line = True` if the instrument has no menu for those settings.

`bench_scan` lists cables under `serial_ports` without opening them. Only the instrument can supply its identity.

**For a new serial family, set `clear_byte=None` in `line_framing`.** The default sends Ctrl-C on each open,
before `*IDN?`, and only the Fluke 45 family may do that. `LineFraming`'s other defaults are the Fluke's
too, so check the line ending, prompts and longest line.

**A cable with no USB serial number** can be found by the USB port it's plugged in to. Set
`allow_usb_port = True`, and the bench file then takes `usb_port`, such as `1-2`, in place of
`usb_serial`. Exactly one of the two is allowed. The link looks at that port alone, and needs the configured USB IDs and exactly one serial node there.
Anything else counts as not plugged in. The port says nothing about what is behind it, so this needs
`clear_byte=None` too. If the family also has limits, set `serial_preview_settings` to cable IDs and line settings that it
accepts, so setup can show proposed limits. `bench_scan` names the family as a hint for a cable
with those USB IDs. Leave the IDs out if its cables have no usual ones.

**An instrument that gives nothing but zeros as its serial number** isn't told from another of its kind by that,
so Beamfind goes by the cable. You need do nothing for it, and the entry has the zeros as `instrument_serial`.
**That's only for one without outputs or limits.** Timers, limits and the journal go by the serial number, so a
second supply, generator or load that gives zeros too is refused.

### Reach an instrument behind a network adapter

`reached_by = (Vxi11(behind_adapter=True),)` is for an instrument on a GPIB bus, behind an adapter that speaks
VXI-11. `src/beamfind/transports/vxi11.py` says what the transport sends and what it never does.

**If it answers `*IDN?`,** declare `identity_sequence = IdentitySequence()`, no `first_listen`, and a row for each model.
On each connection Beamfind asks the adapter, whose serial number has to be the entry's `gateway_serial`, and then the
instrument, whose make and model have to fit. Its serial number isn't checked, and the entry has none. The rest is as over USB,
but its link is open only while a call runs, there's no clear, and after a lost reply the worker opens a new connection.
**A power cycle between two calls goes unnoticed,** since the connection is the adapter's. So don't rely on what
`on_connect` set: ask again before anything that depends on it.

**If its manual has another question for that,** such as `ID?`, declare `IdentitySequence(question="ID?")`, give the
catalog's `common.idn` the same wire, and read the reply in `identity_fields`: maker, model, `none` if it has no serial
number, and a firmware of at most 40 characters without a comma. Read another maker's reply too, so that a stranger
is asked only once. A question from before SCPI may have no `?`, such as `U0X`: its pattern is that program code, and
the form is `internal`. The adapter still gets `*IDN?`, and the instrument never does.
`tests/test_identity_question.py` has an example. The project's safety rules name each such family.

**For the simulator,** put your device behind a `SimGateway` (`src/beamfind/sim/vxi11.py`), as
`sim_adapter` in `src/beamfind/sim/hp66xx.py` does.

**If it can't say who it is,** `src/beamfind/instruments/hp3456a.py` is the example, and the rest of this section is for you.

- **The adapter stands in for the instrument.** The entry gives `address`, `link` and `gateway_serial`. The
  base class opens the connection and accepts the adapter's `*IDN?` by its serial number. So the driver
  has exactly one model row, no `vid`, no `identity_sequence` and no `no_class_requests`, and doesn't override
  `check_identity`. The firmware reads `not reported`.
- **Check the form of every reply,** since nothing else tells you that another instrument is at that address.
- **`ctx.listen(contract)`** takes a reading that the instrument sends unasked. It passes the same identity
  gate as a query, and the audit log says `listened, nothing sent`. `NothingHeard` means that none came in
  time, which is no fault: say what to do at the panel.
- **`*IDN?` goes to the adapter, and every other message to the instrument.** The transport sees to that. It sends
  the instrument nothing until `ctx.listen` has opened its link on this connection. Before the first message on a
  connection, hear a reply in the instrument's own form, as `_check_it_is_one` does, since the adapter's
  serial number says nothing about what is behind it. If the instrument tells its settings, ask for those and check
  every bit of the answer, as `_ask` in `hp3478a.py` does.
- **An instrument from before SCPI takes program codes,** such as `F1`. Give each one an entry whose `pattern`
  is the code itself, or `W10STI` for a number stored in a register, with its page, and send those that belong
  together as one message with `ctx.send_codes([...])`. Leave out of the catalog what must never go out.
- **An ordered reading comes with `ctx.listen` too.** Then a reading that doesn't come leaves the connection usable, and
  you can still put the instrument back.
- **Expect that somebody else changed the instrument between two calls,** since others can use the bus then. After a
  lost reply the instrument may still hold an old one. Allow for both.
- **For setup, declare `first_listen`.** `bench_identify_network` asks the adapter who it is, listens to your
  instrument once, and offers an entry only if `knows` takes what came. So it has to refuse everything that isn't in
  your instrument's own form.

**One with outputs has two conditions,** and `check_driver` refuses it without them:

- **It says who it is.** Beamfind asks it in each call, since the adapter stays connected when somebody puts another
  instrument at that address. An ordinary call asks first. A stop sends its OFF first and asks right after, and what
  it reads counts only if the answer fits. The worker does that, so your driver needs nothing for it.
- **Its class says `over_network = True`,** which it may once it passes `tests/test_behind_adapter.py`.

**On a network port of its own** it's asked once on each connection, serial number included, since a connection leads to
one instrument. A stop on a new connection asks first, as over USB. The same tests run on such a port.

**To add a class there,** write a rig like `SUPPLY` and put it in `BUS_RIGS`, and `on_port` of it in `RIGS`. The tests stay as they are. A rig names a
driver of the class, its limits, its simulator, the calls that set it up, turn it on and stop it, how its ON and OFF look
on the wire, and the names of others that could sit at its address. The tests then hold the bus, refuse it, lose replies
and swap instruments. For a family of a class that says it already, add a rig only if its commands work in another way.

An ON that was lost with its connection can still arrive within 5 s, also after the OFF. We accept that.

### Declare the identity sequence

`identity_sequence` states everything the family sends to learn who an instrument is, so that setup can
ask one that isn't in the bench file yet. `bench_identify` sends it to a USBTMC instrument. Once the user has
approved it, `bench_identify_port` sends it to one on a serial cable, and `bench_identify_network` sends its question
over a network. With `None`, the default,
each connection asks `*IDN?` once and setup can't identify the instrument, so `bench_file_edit` adds it
without checking the entry against it, and says so.

- `IdentitySequence()` is one `*IDN?` and nothing else. That's right for most families.
- `question` is for an instrument on a serial line or behind an adapter whose manual has another one in its
  place. On a serial line, `in_words` says in setup's prompt what it is, as for the BK 8500's `X6A?`.
- `opening` is what opening the link sends by itself, in the words the transport reports it by. For a
  serial family that's the `clear_byte` in its `line_framing`. A transport of your own must report it in
  `opening_clear`, also when the open fails. Otherwise setup takes the failure for one with nothing sent,
  and lets the instrument be asked again.
- `again_after` lists the errors after which `*IDN?` is sent once more. Each must mean that the spoiled
  reply was read to its end.
- `again_if_silent=True` asks `*IDN?` once more if no whole reply came, after silence. Only over a serial line
  without a clear byte, and a model from its manual may have it too. Such an instrument may just have woken up.
- `twice=True` has setup ask `*IDN?` a second time, and refuse an instrument that then says nothing or something else.
  It's for a family whose older ones answer only once after each power-up. An ordinary connection doesn't do it.
- `error_list` and `read_errors` empty the error list afterwards. `read_errors` yields each error as it
  takes it out, and raises `ErrorsRemain` if it can't read the list to its end. Use them only if
  identifying leaves an error there that the next connection would report. A family whose connection empties an error list for
  that reason must declare it.

**Setup and an ordinary connection must send the same.** An `identify` or `read_identity` of the family's
own must ask through `ask_identity`. If the family overrides `check_identity`, override `found_identity` too,
which reads the same reply with no bench file entry. A link of the family's own gets a `check` in `to_node`. It
raises if the open port is another device's, so run it before anything is sent: wrap the function that opens
the port in `checked_open`.
`check_driver` refuses a sequence without them. A subclass doesn't take part with a sequence that it
inherits, so declare it again. If another driver lists the same USB IDs, setup asks only if both declare the
same sequence, have the same link by USB, and both or neither have `no_class_requests`. Setup leaves an instrument alone if its USB IDs and serial
are an entry's, so if yours finds its instrument another way, its first connection can wait up to about
30 s while setup asks that same instrument.

**Some tests name each family:** `tests/test_instrument_wording.py`, `tests/catalog/test_index.py` and, for a serial
one, `tests/test_identify_port.py`. `tests/test_first_contact.py` has the cases for sequences that send more than one
`*IDN?`.

**For a serial family,** the prompt tells the user what is sent and what opening the port does, in words made
from `identity_sequence` and `line_framing`. `open_serial_port` lowers DTR and RTS if `lower_dtr_rts` is set
there, and opening raises them otherwise. A transport that opens its port another way must do what the flag
says. If `validate_unit` (or a load's `unit_problem`) refuses some USB IDs or line settings, refuse them in
`line_problem` too, so that setup opens no port for an entry that couldn't be added. `check_driver` can't
check either of these.

If the instrument's menu has several baud rates, list them in `menu_speeds` under each of the driver's
names, the factory's first. One approval can then cover them all: `bench_identify_port` sends the clear
byte once at each, on one opening of the port, and `*IDN?` only at the first that gives `=>`. This needs a
`clear_byte`, prompts and a `SerialTransport`. The prompt says that `*IDN?` can take 2 s, the catalog's
default deadline, and that the first speed, at 8N1, is the factory setting.

### Implement the hooks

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
   command, queries included. The exceptions are those in [CLAUDE.md](CLAUDE.md#safety-rules-for-code)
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
3. Use `snapshot(ctx)` for current state, `collect_errors(ctx)` for queued errors and
   `busy_reasons(state)` for idle checks from cached state. For outputs, follow
   `Keithley2230._store`. The output summary in `bench_status` reads the cached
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

For an instrument with outputs, implement `outputs_not_off(ctx)` so `bench_file_edit` can
remove it. Read each switchable output afresh and report any that are on or unknown.
See [how setup checks removals](DEVELOPMENT.md#bench-file-edits).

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

### Decide what turn-off must do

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

Meters have `output_bearing=False`. They have no output-off tool and `bench_safe` skips them.
Everything a meter measures is CONFIGURE, current too, and so is the current that it sends through a
part in resistance, continuity and diode tests.

Scopes require `output_bearing=False`. Describe fixed signals through `outputs_inventory()`. The
Tek PROBE COMP signal stays on even after `bench_safe` (Tek user manual 077-0724-00, p. 38). A
clear hung a busy scope on the bench, so the class never sends one, and requires
`stb_mode=StbMode.NONE`. It declares `no_class_requests`, the reason in words. A family over USB can only
put it in other words. Beamfind then calls the transport's `bar_class_requests` to block USBTMC clears and status-byte
reads, on every connection and in setup. Another class whose instruments mustn't get them declares the
same. The class's `quarantine_exit` is `"reenumeration"`. The MSO2000's driver also sets
`reauthorize_on_quarantine=True`, to try resetting the USB link once per quarantine
(`src/beamfind/scope/incident.py`).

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

Before an energizing or destructive write, re-read the facts it depends on in the same sequence.
Refuse a mismatch. Call `ctx.commit(effect, detail, values, timer_s=...)` before the write so the
worker checks approval and syncs the intent. For a generator, `values` maps each channel to
its envelope as a `LevelRange`. For a supply, map each affected output to a `ChannelLimit`.
For each quantity use the larger of the requested value and what the supply will hold.
See step 9 for the limits gate.

For a supply turn-on, check every output that will go live. Verify requested caps and read back
the timer setting before switching on the master. Only a prompt can authorize disabling the timer.
Above an output's high-voltage line, require the preview's exact `high_voltage` text and a
prompt, and refuse an armed call even inside its grant (`src/beamfind/supply/high_voltage.py`).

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
   verification on, it must also be verified. A [model from its manual](#a-model-from-its-manual) cites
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

## 7. Test the driver and the safety checks

Use `tests/conftest.py`'s `unit_config` fixture, put `state_dir` under `tmp_path` and pass one
fake clock to the app. Use `short_socket_path` for Unix sockets. Tests must never open real
hardware or use real bench state.

- Run the equipment class's conformance suite first. For generators, loads and supplies,
  [section 3](#3-split-the-code-by-equipment-class-family-and-model) says how. A meter on USBTMC runs its `USBTMC_CHECKS`, as
  `tests/instruments/test_keysight34461a.py` does, and one behind a network adapter that answers `*IDN?` its
  `NETWORK_CHECKS`, as `test_hp34401a.py` beside it does. That one runs them on its serial line too: with
  several links, `make_sim.entry` has the fields by which the entry picks one. For a serial line with prompts, follow
  `tests/instruments/test_fluke45.py`. Parametrize over `CHECKS` in `tests/meter/conformance.py`
  and await `run_conformance(FAMILY, make_sim, tmp_path=tmp_path, panel=PANEL, only=check)`.
  Its `make_sim` takes `clock=`, `serial=` and `line_settings=`. Supply the family's `Panel`
  actions so the rig can take back the panel and cycle power. It runs a real
  worker and serial transport with the simulator on one fake clock.
- A new scope family gets the conformance
  checks for free. Follow `tests/instruments/test_tek_mso2000_hooks.py`. Parametrize your family's
  `test_conformance` over `CHECKS` and await
  `run_conformance(family, make_sim, tmp_path=..., only=check, channel_off=..., error_read=...,
  learn_add=...)` from `tests/scope/conformance.py`. Your `make_sim` takes `clock=` and `serial=`,
  unlike the driver's `simulator` factory in step 6. Your `learn_add(text, unit)` adds one message
  unit to the family's setup text. The checks exercise hooks through a worker, including readbacks,
  setups and waveform transfers. The module docstring lists assumptions from the first
  family. Adapt those that do not hold for the next one.

  The `bench` fixture in `tests/scope/bench.py` takes a `family`, on the simulated Tek.
  `tests/scope/made_up.py` has some that nobody owns: use it to test what a type or the base asks of
  one. The rest of the scope class suite in `tests/scope/` runs on Tek alone.
- Add family tests for identity mismatches, unavailable channels, malformed replies and lost
  connections. For outputs, test a stop during a lease, drain and quarantine. Verify the commands
  sent and the reported states.
- `tests/safety_oracle.py` compares supply transitions with journaled approvals in the same step.
  A turn-on, live setpoint change or loosening of protection needs a matching intent before the
  write. It also checks limits and reported state. `tests/test_safety_oracle.py` feeds it
  synthetic violations to show it catches them.
- `tests/test_safety_property.py` uses Hypothesis to mix MCP calls, panel actions, faults and
  clock changes on both supply layouts. Its machines run with no approval, with an arming grant and with a limits raise. For
  scopes, `tests/test_scope_property.py` and `tests/scope_oracle.py` check captures, panel changes
  and recovery. The property test for supplies runs on the Keithley alone. For the other classes with outputs,
  `tests/supply_check.py`, `tests/generator_check.py` and `tests/load_check.py` judge what a test did.
- `tools/safety_mutants.py` breaks one guard at a time in temporary copies. A test must catch each
  mutant with an assertion. A crash or import error does not count. The `MUTANTS` list is
  **append-only**. Add a mutant for a new guard, judged by a test that reaches it every
  time. See [The mutation check](DEVELOPMENT.md#the-mutation-check).

Set a test budget before you start, and keep to the tenets in [CLAUDE.md](CLAUDE.md#how-much-to-test). For a family
on a class that Beamfind has, 10 to 35 functions of its own have been enough, beside the class's checks:
identity and model rows, catalog facts, the simulator, and what this family does in its own way. For a hook or
tool of its own, cover the ordinary case, the refusal, the turn-off path and one fault of each kind. Add one
mutant for each safety-check rule.

Never weaken the oracle, property test or mutation check to make a test pass. Before submitting,
run [all four checks](DEVELOPMENT.md#checks) at full depth and read the results.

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

## 9. Handle limits for families that have them

**Generators, loads and supplies with separate switches get all of this from their class.** The rest of this
section is for a supply with one main switch, as the Keithley, or for a class of your own. For a new class, use the steps in
`src/beamfind/limit_changes.py` ([what the output classes share](#share-what-the-output-classes-share)), not
the Keithley's `SupplyLimitsTools`. The examples below use supply limits. For the signed range and load rules, see
[Generator families](#generator-families).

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
[bench sheet result](bench-sheets/README.md) for that model. The report ends with the commands.

1. Read the last line. **Only "Every cited query was answered, with no error" confirms the model.**
   "Every other" means that a line above names queries that weren't seen and that `command_query` doesn't
   take: only a tool may send them, the catalog cites them without their argument, or the supply
   lacks the option they need. Look at each.
   Otherwise it says INCOMPLETE and why, such as an error, a gap in the log or a query that's missing, and
   it takes another run.
2. Check the steps, and read the line "Settings not tried". Nobody has seen those work on this model: they
   still rest on the manual's page. If one of them matters, ask for it before you confirm the model.
3. In the catalog, copy each query's text into `verified_by_profile` under the row's profile, with the issue's
   number as its record.
4. Add the report's firmware, exactly as it stands there, to the row's `bench_checked`. Change
   `checked_text` with it.
5. Go through the driver's list in [`bench-sheets/untested/`](bench-sheets/untested/README.md). For each precaution
   that the report settles, change what its entry says, and take the entry and its tags out. A report can settle
   one without confirming the model.
6. Release it. The `unconfirmed` line in people's bench files is then no longer needed.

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
