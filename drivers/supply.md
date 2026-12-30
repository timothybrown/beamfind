# Writing a power supply's driver

**Read [the overview](../DRIVERS.md) first.** This page has only what a supply needs.
For one with a main switch, read [outputs](outputs.md) too.

## The families Beamfind has

The families in `src/beamfind/instruments/`, by class. Each one's `model` is its file's name.

| Class | Families | What they're an example of |
|---|---|---|
| `MainSwitchSupply` | `keithley2230.py` | Its own sequences, remote mode, output checks and protection |
| `SeparateSwitchSupply` | `rigol_dp800.py` | The plain case |
| | `hp66xx.py` | Behind a network adapter |
| | `hp_e3631a.py` | One switch for all outputs (`one_switch`), an output with negative volts, and two links: behind a network adapter, or a serial line where it's known by its cable and may have to be put in remote first |
| | `korad_ka.py` | A serial line, and known by its cable (`known_by_its_cable`): a stop sends its OFF before it asks who's there |
| | `siglent_spd.py` | A USB link that keeps pauses, and an output that nothing can read: a stop of all others sends that one its OFF too |
| | `siglent_spd1000x.py` | A sister of the last one with one output: its status word has other places, which its rows say |
| | `owon_spe.py` | A serial line that ends each answer with a line feed. It gives a serial number, so it's asked who it is once on each connection |

## Supply families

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
  and `Driver.own_stop`. The separate type also uses the modules that
  [the output classes share](outputs.md#share-what-the-output-classes-share), all but
  `cover.py`, and the Keithley `supply/combine.py` for its series and parallel outputs.

Don't set `instrument_label` in `SupplyDriver` or `MainSwitchSupply`: it would change what the
Keithley's reports call the instrument.

### A supply with a switch for each output

Subclass `SeparateSwitchSupply` and follow `RigolDP800` in `src/beamfind/instruments/rigol_dp800.py`.
The class owns the eight tools, the order of everything they send, the approval's text, the timer and
every turn-off. Your family translates. It never decides whether something may go out.

`check_class` wants a `local_key` (the panel key that ends remote) or `keys_return` (below), over USB
`no_class_requests` with the reason, `words` (below), a `check_wire` of your own and `SupplyModelRow`
entries, and refuses an override of the class's own methods. Leave `limits_model` alone. A row without
`channels` is a model that Beamfind only recognises.

Implement the synchronous hooks in `src/beamfind/supply/hooks.py`. The last five rows have a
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
| `caution` | What a turn-on's prompt warns of, by how the supply was read last, such as that it senses at the load. No I/O |
| `why_unknown` | Why the last read of an output came out unknown, if the family can tell, and what a person does then. A refusal, a stop and the status show it. No I/O |

Say what holds for your family alone in these class attributes. A family that forgets one it needs
doesn't load:

| Attribute | What it says |
|---|---|
| `words` | A `SupplyWords`: how long an ON can take, how a second output follows, how a person raises a shutoff at the panel, why an output may stay off with no trip to show for it, and what a person stops it with |
| `keys_return` | On a supply with neither a key nor a command that ends remote: when its keys come back. It has no `local_key`, and its `release_panel` sends nothing. Set `left_in = "unknown"` with it, so that `bench_status` doesn't call it local |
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
`hp66xx.py`, `hp_e3631a.py`, `siglent_spd.py`, `siglent_spd1000x.py` and `owon_spe.py`, the supply check judges every
test and a random play over all tools instead, from a log that writes what went over the line down in
the check's words (`tests/korad_log.py`, `tests/hp66xx_log.py`, `tests/hp_e3631a_log.py`, `tests/spd_log.py`, `tests/spe_log.py`). They share a rig,
`supply_served` in `tests/instruments/korad_rig.py`.

## Before a supply turns on

For a supply turn-on, check every output that will go live. Verify requested caps and read back
the timer setting before switching on the master. Only a prompt can authorize disabling the timer.
Above an output's high-voltage line, require the preview's exact `high_voltage` text and a
prompt, and refuse an armed call even inside its grant (`src/beamfind/supply/high_voltage.py`).

## The safety oracle and the property test

- `tests/safety_oracle.py` compares supply transitions with journaled approvals in the same step.
  A turn-on, live setpoint change or loosening of protection needs a matching intent before the
  write. It also checks limits and reported state. `tests/test_safety_oracle.py` feeds it
  synthetic violations to show it catches them.
- `tests/test_safety_property.py` uses Hypothesis to mix MCP calls, panel actions, faults and
  clock changes on both supply layouts. Its machines run with no approval, with an arming grant and with a limits raise.
  The property test for supplies runs on the Keithley alone. For the other classes with outputs,
  `tests/supply_check.py`, `tests/generator_check.py` and `tests/load_check.py` judge what a test did.
