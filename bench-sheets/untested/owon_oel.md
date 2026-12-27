# OWON OEL (`owon_oel`)

[How to use this list](README.md). "The sheet" is [load.md](../load.md). Our own OEL1520 with firmware V1.5.0 has settled the rest, most of it at 5 V and 0.2 A.

## owon-short-live

- **What we do:** The page says not to press SHORT while the input is on, and the sheet says never to press it.
- **What isn't known:** Whether the load still shuts itself off then. If it doesn't, only the source limits the current.
- **What settles it:** No step yet. It takes a source that can stand a short, and somebody who watches it.
- **If it turns out fine:** Take the sentence off the page. Beamfind still turns no input on while SHORT is on.

## owon-other-trips

- **What we do:** The page says that we haven't tried the power switch after a shutoff for voltage or power. Beamfind asks for it after each one, whatever caused it.
- **What isn't known:** Whether the power switch clears these two as well. It cleared one for current every time.
- **What settles it:** No step yet. Steps 19 and 20 of the sheet try it for current only.
- **If it turns out fine:** Take the sentence off the page.

## owon-write-gap

- **What we do:** Beamfind waits 0.25 s after each command that gets no answer.
- **What isn't known:** How short that can be. Two pairs of commands worked at 20 ms on our load, and the others weren't tried any sooner.
- **What settles it:** No step yet. Beamfind always waits, so it takes a program of its own.
- **If it turns out fine:** Shorten `WRITE_GAP_S` to what lost nothing, with some room. A turn-on, which sets the load up first, is then done sooner.

## owon-oel85

- **What we do:** An OEL85 is only identified. Beamfind shows its input as unknown and refuses to set it or turn it on. It sends a turn-off, but can't confirm it.
- **What isn't known:** Whether an OEL85 answers and does the same as the smaller loads. Nobody has tried one with Beamfind.
- **What settles it:** No step yet. The sheet isn't for an OEL85.
- **If it turns out fine:** Drive it. That's a task of its own, with commands from its own manual, since its panel and its ratings differ. Then `_UNSUPPORTED`, `read_problem`, INSTRUMENTS.md, the page and the load's section in `src/beamfind/guides/setup.md` change.
