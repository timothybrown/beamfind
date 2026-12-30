# Writing a relay switch's driver

**Read [the overview](../DRIVERS.md) first.** This page has only what a relay switch needs.

## The families Beamfind has

The families in `src/beamfind/instruments/`, by class. Each one's `model` is its file's name.

| Class | Families | What they're an example of |
|---|---|---|
| `SwitchDriver` | `hp3488a.py` | See [relay switches](#relay-switches) |

## Relay switches

Subclass `SwitchDriver` from `src/beamfind/switch/driver.py`. The class owns the four tools and the order: read
what's on a common, open all of it, read again, close. It has no outputs and no limits, but is asked who it is at each
call (`asked_each_call`), and its bench-file entry has `parts` (`takes_parts`). Give each model a `SwitchModelRow`
with its catalog profile. Follow `HP3488A` in `src/beamfind/instruments/hp3488a.py`.

The family says which relays share a common (`part_problem`, `fit`), how one is read and moved (`contact`, `close`,
`open`, `open_cards`), what the switch says of itself and its cards (`survey`), what it complains of (`trouble`), and
what its display takes (`message_problem`, `show`).
