# Writing a meter's or a counter's driver

**Read [the overview](../DRIVERS.md) first.** This page has only what a meter or a frequency counter needs.

## The families Beamfind has

The families in `src/beamfind/instruments/`, by class. Each one's `model` is its file's name.

| Class | Families | What they're an example of |
|---|---|---|
| `Multimeter` | `fluke45.py` | A serial line with prompts, and a command profile picked from the identified `MeterModelRow` |
| | see [meter families](#meter-families) | |
| `Counter` | `hp5335a.py` | Behind a network adapter |

## Meter families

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
each measurement, and sends neither if it can't read it. `hp34401a.py` is on the same base, and `fluke8846a.py` is that driver with what differs. `siglent_sdm.py` shares more with the 34461A's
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

A meter on a serial cable also needs what [Find a serial instrument](links.md#find-a-serial-instrument) says.

## No outputs

Meters have `output_bearing=False`. They have no output-off tool and `bench_safe` skips them.
Everything a meter measures is CONFIGURE, current too, and so is the current that it sends through a
part in resistance, continuity and diode tests.

## A meter's tests

A meter on USBTMC runs its `USBTMC_CHECKS`, as
`tests/instruments/test_keysight34461a.py` does, and one behind a network adapter that answers `*IDN?` its
`NETWORK_CHECKS`, as `test_hp34401a.py` beside it does. That one runs them on its serial line too: with
several links, `make_sim.entry` has the fields by which the entry picks one. For a serial line with prompts, follow
`tests/instruments/test_fluke45.py`. Parametrize over `CHECKS` in `tests/meter/conformance.py`
and await `run_conformance(FAMILY, make_sim, tmp_path=tmp_path, panel=PANEL, only=check)`.
Its `make_sim` takes `clock=`, `serial=` and `line_settings=`. Supply the family's `Panel`
actions so the rig can take back the panel and cycle power. It runs a real
worker and serial transport with the simulator on one fake clock.
