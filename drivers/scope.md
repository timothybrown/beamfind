# Writing an oscilloscope's driver

**Read [the overview](../DRIVERS.md) first.** This page has only what a scope needs.

## The families Beamfind has

The families in `src/beamfind/instruments/`, by class. Each one's `model` is its file's name.

| Class | Families | What they're an example of |
|---|---|---|
| `CountingScope` | `tek_mso2000.py` | On `TekScope` (`_tek_scope.py`), which has what Tektronix's scopes speak alike |
| | `tek_tds.py`, `tek_tds2000.py` | Behind a network adapter, and over USB. Both are on `TekTDSScope` (`_tek_tds.py`): records that say what they are, bitmaps as pictures and setups that go back setting by setting |
| `UncountedScope` | `rigol_ds1000z.py`, `rigol_dho800.py`, `rigol_mho900.py`, `rigol_mso5000.py` | On `RigolScope` (`_rigol_scope.py`), which has most of all four. The MHO900 is built on the DHO800. Each file has a second driver, with `_s` at the end of its name, for the models with a generator. For the MSO5000 and MHO900, whose generator is an option, the user says which one it takes (`OptionPair`). It's a `GeneratorScope` too (`scope/with_generator.py`), which reads the generator and switches it off |
| | `siglent_sds.py`, `siglent_sds1000xe.py` | They give the scope's own samples, not the points of the screen |
| `EventScope` | `keysight_infiniivision.py` | An `UncountedScope` that marks a trigger. A running scope gives a condensed record, a stopped one its own samples |
| `AnalogScope` | `tek_2400.py` | No recording |

## Scope families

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
  `most_points`. One that sends its own samples only sometimes has `own_points` and `others_are` too, and one that
  takes no record length `chooses_its_length`. `rolls_by_itself`, `stopped_keeps_its_time` and `auto_reads_as_a_number` are for scopes that do
  so. `waveform_read` raises `Turned` if the numbers that scale the points changed while they
  were read. **Never make up a count:** one that isn't the
  scope's own satisfies every check, and an old recording passes as a new one.
- **`EventScope`** (`src/beamfind/scope/events.py`), a type of `UncountedScope`, if it has no counter but registers
  that say what happened since they were last read: a trigger came, the scope was started, it's armed, a key was
  pressed. It forces and compares nothing. The family gives `read_marks`, which reads all four, and nothing else may
  read them, a direct command neither. **All four have to be the scope's own.** The samples that a stopped recording
  lacks go into the waveform's `sentinel_codes`: that's how a part of one is told from a whole.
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

## Fixed signals and clears

Scopes require `output_bearing=False`. Only one with a generator inside has outputs: build it on `GeneratorScope`
(`src/beamfind/scope/with_generator.py`), which reads them and switches them off. Describe fixed signals through `outputs_inventory()`. The
Tek PROBE COMP signal stays on even after `bench_safe` (Tek user manual 077-0724-00, p. 38). A
clear hung a busy scope on the bench, so the class never sends one, and requires
`stb_mode=StbMode.NONE`. It declares `no_class_requests`, the reason in words. A family over USB can only
put it in other words. Beamfind then calls the transport's `bar_class_requests` to block USBTMC clears and status-byte
reads, on every connection and in setup. Another class whose instruments mustn't get them declares the
same. The class's `quarantine_exit` is `"reenumeration"`. The MSO2000's driver also sets
`reauthorize_on_quarantine=True`, to try resetting the USB link once per quarantine
(`src/beamfind/scope/incident.py`).

## A scope's tests

A new scope family gets the conformance
checks for free. Follow `tests/instruments/test_tek_mso2000_hooks.py`. Parametrize your family's
`test_conformance` over `CHECKS` and await
`run_conformance(family, make_sim, tmp_path=..., only=check, channel_off=..., error_read=...,
learn_add=...)` from `tests/scope/conformance.py`. Your `make_sim` takes `clock=` and `serial=`,
unlike the driver's `simulator` factory in [step 6](family.md#6-build-the-simulator). Your `learn_add(text, unit)` adds one message
unit to the family's setup text. The checks exercise hooks through a worker, including readbacks,
setups and waveform transfers. The module docstring lists assumptions from the first
family. Adapt those that do not hold for the next one.

The `bench` fixture in `tests/scope/bench.py` takes a `family`, on the simulated Tek.
`tests/scope/made_up.py` has some that nobody owns: use it to test what a type or the base asks of
one. The rest of the scope class suite in `tests/scope/` runs on Tek alone.

For scopes, `tests/test_scope_property.py` and `tests/scope_oracle.py` check captures, panel changes
and recovery.
