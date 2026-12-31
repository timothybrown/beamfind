# Writing an electronic load's driver

**Read [the overview](../DRIVERS.md) first.** This page has only what a load needs.

## The families Beamfind has

The families in `src/beamfind/instruments/`, by class. Each one's `model` is its file's name.

| Class | Families | What they're an example of |
|---|---|---|
| `LoadDriver` | `owon_oel.py` | A transport of its own |
| | `bk_8500.py`, `itech_it8500.py` | On `FramedLoad` (in `bk_8500.py`): frames of 26 bytes, `X6A?` in place of `*IDN?`, and limits at which the load only holds |

## Load families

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
only `read_changed` and `put_setting` do any I/O. `reads_input`, `input_state`, `found_local`, `observe_protection`,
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
| What only some loads have | `why_unknown` says why a reply about the input is neither on nor off, and what to do. `beside` returns the readings and trip flags in that same reply. `own_limit` gives the load's own setting that caps a setpoint, `off_by` how far a reading can be off, and `amps_doubt` what the prompt says that nobody knows of the shutoff at these amps. |
| The load's own limits | The class decides which go out, and puts them back once the input reads off. `read_changed` gives each setting that a turn-on may change, by name, in the order that they're sent in, and `put_setting` sends one. If there are more than the three levels, `limited_by` names the bench limit for each, `with_amps` what goes with a new level for the shutoff in amps, such as its switch, `part_of` the setting that a switch or a delay belongs to, `shown` the levels as people see them, and `said` the words for each. `most_sent` has the highest levels that the catalog can send. |

An unread value is `None` or unknown, never a default. Keep a shutoff setting that reads 0 as 0, since
it may mean no protection. A setter only sends. The class reads back every setting.

**Limits.** The bench file gives `volts`, `amps` and `watts` for `INPUT`, each above 0 or `"none"`
for the model's rating. The rating is known only once the load is identified, so `resolve` raises
until then. A turn-off never reads the limits. The class writes the shutoff settings only after a
turn-on's commit, with the input off, and never above the limits, or to put back what one changed, with
the input read off. Lowering a limit with the input on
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
