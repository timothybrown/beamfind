# Writing a generator's driver

**Read [the overview](../DRIVERS.md) first.** This page has only what a generator needs.

## The families Beamfind has

The families in `src/beamfind/instruments/`, by class. Each one's `model` is its file's name.

| Class | Families | What they're an example of |
|---|---|---|
| `GeneratorDriver` | `tek_afg.py`, `tek_afg3000.py` | One channel. The second is a subclass of the first, from its manuals |
| | `siglent_sdg.py`, `rigol_dg1000z.py` and, on that one, `rigol_dg800.py` | Two channels, on `TwoChannelGenerator` (`_two_channels.py`). Rigol's are asked for each value by itself, on `ScpiGenerator` (`_scpi_generator.py`) |
| | `keysight33220a.py` | One channel, on `ScpiGenerator` too: its `at` leaves the channel's number out of each command |

## Generator families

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
every supported mode fit the class's [peak calculation](../guide/generator.md#using-the-generator).

For two channels, or for one from its manual, subclass `TwoChannelGenerator` (`_two_channels.py`) and give each model a `TwoChannelRow`. It
has the ranges, the order of settings, reading back, and what goes for a sweep, bursts and FM. The family gives
its words and the lists of what it takes, what can change only while the output is off and what can go past the
levels, as `SiglentSDG` and `RigolDG1000Z` do. If each value has a question of its own in SCPI, subclass
`ScpiGenerator` in its place. It asks them, reads the error list, and sets back what a mode has from its last use.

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
| Output state and switching | `read_output` returns on, off or unknown. `output_entry` and `output_state` identify and decode output queries, with the channel that was asked about. The class also calls `read_output` before a restart. If that interrupts your family's panel, say so in its guide page, as [the load's](../guide/load.md#the-loads-panel) does. `send_on` requires a commit. `send_off` only sends the stop. The class verifies it, and sends it once more to an output that still reads on. Set `off_gap_s` if an instrument can lose one channel's OFF behind another's. Set `settle_s` if its output can give the signal from before a setting for a while: a turn-on then waits that long, reads everything after it and sends no more settings. Override `unknown_because` where an answer leaves it open whether an output is off, as with one that a signal from outside can gate: the status and a stop's result then say why, and how to end it. Override `send_trigger` for a manual trigger. |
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
[when it ends](../guide/generator.md#change-a-live-signal). Tightening limits or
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
