# The door: let another program look at the bench

Beside the socket that Claude Code uses, Beamfind has a second one, the door. A program of yours can look at the bench through it, have the instruments read, get the recordings and pictures that Claude took, and stop everything, and nothing else. It can't turn anything on or change a setting, and nothing that comes through it approves anything.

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
| `{"ask": "read_now"}` | Every instrument that's free is read once. The answer comes at once, and the values with the next view |
| `{"ask": "capture", "id": "c-20270101-140212-3fa9", "channel": "CH1"}` | A recording that Beamfind saved, ready to draw |
| `{"ask": "picture", "instrument": "scope"}` | The last picture that Claude took of a scope's screen |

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
| `kind`, `model`, `display` | What it is, and what its own display is like in three words: how it lights (`led`, `lcd`, `vfd` or `crt`), what it can draw (`numeric`, `alpha`, `matrix` or `screen`) and its color, which a `screen` may not have. `model` is null until it has answered |
| `health` | Whether Beamfind can use it |
| `last_answered` | When it last answered anything, or null if it hasn't since Beamfind started |
| `on_usb` | True if it's on USB now and nobody has asked it since it came. It's never true for one on a serial cable or a network |
| `running`, `holder` | The call that runs on it, and which session holds it. If `holders_known` at the top is false, Beamfind couldn't tell at that moment |
| `panel_stop` | How to stop it at its panel. Empty if Beamfind has no words for it |
| `outputs` | See below |
| `readings` | What was last read, each with its unit, the step of its last digit (`resolution`, if the meter's driver knows it), when it was read (`read_at`), and whether it `may_be_older`: a meter's latest reading can be from long before. After Claude turns an output on or changes its settings, that output has its settings as Beamfind read them back, and no measured values, since those may still be settling. It's empty once anything else has changed. An output that's `unknown` has none |
| `picture_at` | When Claude last took a picture of a scope's screen. Ask for it with `picture` |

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

## Read now

`instruments` says for each instrument whether its reading has `started`. If not, `why` says so:

- `in_use`: a session holds it, or a call runs or waits.
- `panel`: the user took its panel back.
- `fault`: it's set aside after a fault.
- `takes_panel`: reading it takes its panel for a moment, so it's read only without `repeat`.
- `off`: it can't be reached. Without `repeat`, Beamfind tries it once.
- `failed`: with `repeat`, its last reading failed.
- `no_reading`: with `repeat`, it gave no reading the last time, such as a meter in Hold or a counter without a signal.
- `bus`: a session called an instrument on its GPIB bus in the last minute, or an output there may be on. A reading that doesn't come could keep the bus for 15 seconds, and a session's log would have a hole.
- `shares_bus`: others share its GPIB bus, so it's read only without `repeat`.
- `never`: Beamfind doesn't read this kind by itself, such as a scope, a relay switch or a model that nobody has confirmed yet. Without `repeat`, one that was off is still tried once.

**To read again and again, add `"repeat": true` from the second time on.** Then nobody at a panel is disturbed, the GPIB bus stays free, and an instrument that's off isn't tried each time. The instruments behind one GPIB adapter are read or tried one after another, so the last of them can take a minute. Stop after a few minutes: each reading goes into the audit log, and each can lose its reply, which sets the instrument aside.

## A recording

`id` is the recording's ID, as Claude gets it from a capture. `channel` is one of its channels, or `digital` for its digital lines. Add `start_s` and `stop_s` for a part of it, in seconds. Time 0 is the trigger, if there was one. Without them you get the whole recording.

- `instrument` and `taken_at` say which scope it's from, and when Beamfind read it there. If `may_be_older` is true, it was on the scope's screen already, and nobody knows since when.
- `trigger` says how it came about: `triggered`, `forced` (Beamfind didn't wait for a trigger), `new` (nobody knows by what) or `reused` (it was there already). With the other three, time 0 may not be a trigger.
- **The trigger can have come hours before `taken_at`,** if Claude armed the scope and fetched the recording later. `triggered_between` has the two times that it came between, or null if Beamfind has no such times.
- `unit` is the unit of its values: usually V, and `unknown` if the scope didn't say.
- **Up to 2,000 points** come as they are, in `times_s` and `values`. **More than that** come as up to 1,000 columns: `low` and `high` are the lowest and the highest value in each, and `low_times_s` and `high_times_s` say when. So a spike of a single point still shows.
- **A null is a gap.** The scope had no value there, or the signal went past the edge of its range. Leave it empty, and don't draw a line across it or a zero. A column with some values and some gaps has its `low` and `high`, and true in `gaps`.
- `from_s` and `to_s` are the times that the answer covers. Draw the time axis from one to the other, also if the values begin later or end earlier.
- **Show the `notes` beside the plot.** They say what's in doubt, such as a signal that was cut off or a channel that the scope inverted. `recording_notes` has what Beamfind noted when it took the recording, for all its channels. Show those too: one may say that the recording isn't whole.
- For `digital`, `lines` names the lines. `words` has their levels at each time in `times_s`, with D0 as the lowest bit. Each word holds until the next. At most 2,000 changes come. `shown_to_s` says how far they go, so draw no further. `cut` is true if there are more after that.

Beamfind deletes recordings after 7 days, or sooner when they pass 2 GiB in total. Keep what you want to show for longer.

## A picture

`png` is the picture in base64, and `taken_at` says when Claude took it. Beamfind keeps the last one of each scope until it restarts. It doesn't look inside: if the scope's screen showed its serial number, so does the picture.
