# The door: let another program look at the bench

Beside the socket that Claude Code uses, Beamfind has a second one, the door. A program of yours can look at the bench through it and stop everything, and nothing else. It can't turn anything on or change a setting, and nothing that comes through it approves anything.

To see what it gives, run this on the lab machine:

```sh
beamfind view
```

It prints JSON, asks no instrument anything and shows what Beamfind and Claude last read. To read about the bench yourself, `beamfind status` is better.

## Ask it

The door is at `$XDG_RUNTIME_DIR/beamfind-door/door.sock`. It's there while Beamfind runs, and only your account can open it. Looking never starts Beamfind. For a simulated service, give `beamfindd` a place with `--door PATH`.

Send one line of JSON. One line comes back, and the connection closes.

| Send | You get |
|---|---|
| `{"ask": "view"}` | The bench as it is now |
| `{"ask": "stop"}` | Everything is sent a stop, as by `bench_safe`, and you get what each output then read |

Anything else gets an `error`. Every answer has `"door": 1`. That number moves only when a field is renamed or removed, so check it. New fields can come at any time. There are whole answers in [`tests/door/samples/`](../tests/door/samples).

All times are Unix times by the lab machine's clock. Compare them with the answer's own `time`.

## The view

**`bench`** sums it up:

- `word` is the first of these that fits. It counts only outputs that can be read. **So never show it without the next three points.**
  - `on`: at least one output reads on.
  - `unknown`: Beamfind can't tell for at least one.
  - `answering_off`: every output that it could read was last read off, but an instrument with outputs can't be reached.
  - `last_read_off`: every output was last read off.
- `cannot_switch` has the outputs that no stop reaches or that can't be read, such as a generator's Trigger Out: the instrument, the output's name and what it is. Some have no name (null), such as a scope's signal for its probes.
- `voltage_left` has the outputs that are off but still had voltage on them.
- `not_reached` has the instruments that can't be reached or identified, and that Beamfind doesn't know to have been on. Mostly they're just switched off. One that went quiet while it was on counts as `unknown`, and so does one that Beamfind hasn't tried since it started.
- `on` and `unknown` list the outputs behind the word.

**`instruments`** has one entry each:

| Field | What it says |
|---|---|
| `kind`, `model`, `display` | What it is, and what its own display is like. `model` is null until it has answered |
| `health` | Whether Beamfind can use it |
| `running`, `holder` | The call that runs on it, and which session holds it. If `holders_known` at the top is false, Beamfind couldn't tell at that moment |
| `panel_stop` | How to stop it at its panel. Empty if Beamfind has no words for it |
| `outputs` | See below |
| `readings` | What the last reading gave, each with its unit, the step of its last digit (`resolution`, if the meter's driver knows it), when it was read (`read_at`), and whether it `may_be_older`: a meter's latest reading can be from long before. It's empty once anything has changed since. An output that's `unknown` has none |
| `picture_at` | When Claude last took a picture of a scope's screen |

An output's `state` is one of these:

- **`on`**: it read on at `read_at`.
- **`last_read_off`**: it read off at `read_at`, and somebody may have used the panel since. Don't show it as plain "off": Beamfind hears of a key at the panel only at its next call to the instrument.
- **`unknown`**: Beamfind can't tell. Never show it as off. A Keithley's output whose own timer has run out is unknown too, until somebody reads it.

`timer` says when it goes off by itself (`off_at`, or null if that isn't known to the second), and whether Beamfind or the instrument sees to that. `no_timer` means that it stays on. `approved_by` says which session last turned it on or changed it while it was on, when, and whether you said yes to that call (`prompt`) or to a grant (`arming`). On a Keithley it's always the turn-on. `may_turn_on` lists the grants that let a session turn it on without asking.

## The stop

- `all_off` is true only if every output that can be switched read off. Check `cannot_switch` too.
- **If `again` is true, send the stop again.** Beamfind was just ending, and not every output read off. Do the same if no whole answer comes.
- An output that isn't `off` may be on. `panel_stop` says what to do at the instrument.

**A stop in a program is an extra.** [Know the stop at the panel](safety.md#bench-safety-rules) before you turn anything on.
