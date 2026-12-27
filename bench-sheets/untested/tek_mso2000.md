# Tektronix MSO/DPO2000 and 2000B (`tek_mso2000`)

[How to use this list](README.md). The driver is confirmed on an MSO2024B with firmware v1.56, so this is only what's still open. "The sheet" is [scope.md](../scope.md).

## mso2000-network

- **What we do:** The scope's way over a network, with Tektronix's DPO2CONN module, is marked as not tried. A notice and the page say so.
- **What isn't known:** Whether Beamfind works over it.
- **What settles it:** The sheet, part 7.
- **If it turns out fine:** Take `untried=True` out of `reached_by`, and the sentences off the page, `guide/bench-file.md`, INSTRUMENTS.md and part 7.

## mso2000-probe-ratio

- **What we do:** If the scope names a probe, Beamfind takes it that the probe sets its own ratio, and refuses `probe_ratio`.
- **What isn't known:** Whether every probe that the scope names does that. On our bench it has only ever said that it detects none.
- **What settles it:** The sheet, step 5, with a probe that the scope names.
- **If it turns out fine:** If the scope takes a ratio for such a probe, let `require_probe_ratio` and `probe_ratio_settable` pass it.

## mso2000-aux-trigger

- **What we do:** The auxiliary input can't be chosen as the trigger's source, and isn't named if somebody chose it at the panel.
- **What isn't known:** What the scope answers about that input. Ours has none, so nobody could ask.
- **What settles it:** No step yet. It takes a model with that input.
- **If it turns out fine:** Take `_refuse_aux` out of `scope/configure.py` and let the source be `aux`, name it in `_source`, and let the catalog's `trigger.source` take it.

## mso2000-lines-off

- **What we do:** Before each of four questions about a digital record, Beamfind asks of every line in it whether it's on.
- **What isn't known:** Whether such a question hangs the scope if all lines are off. One about a channel that's off does.
- **What settles it:** No step yet, and trying it may hang the scope.
- **If it turns out fine:** Ask once, at the start of `digital_read`.

## mso2000-lines-wait

- **What we do:** The page and the sheet say to wait a few seconds between turning digital lines on and a recording.
- **What isn't known:** Why the scope hung once, in a Single that began 0.3 s after all sixteen were turned on. Three more tries went well.
- **What settles it:** No step yet: step 16 of the sheet waits, too.
- **If it turns out fine:** After many more tries without a hang, take the advice off the page and out of step 16.
