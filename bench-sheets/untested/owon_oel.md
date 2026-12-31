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

- **What we do:** Beamfind waits 0.25 s after it takes control of the load, hands the panel back or turns the input on or off. After a setting with the input off it waits 0.05 s: our load lost none at 20 ms.
- **What isn't known:** How short the others can be.
- **What settles it:** No step yet. Beamfind always waits, so it takes a program of its own.
- **If it turns out fine:** Shorten `WRITE_GAP_S` to what lost nothing, with some room. Each reading of a load that nobody holds is then done sooner. A change with the input on keeps its 0.25 s, since the current takes that long to follow.

## owon-put-back

- **What we do:** Behind a stop that read off, with no shutoff reported, Beamfind sets the load's own shutoffs back to what they were before the turn-on. A turn-on sends the same three commands with the input off.
- **What isn't known:** Whether a real load takes them right behind a stop, and whether it takes the 320 W that ours came with. Its firmware crashed twice on a write after a shutoff, so then nothing is sent.
- **What settles it:** The sheet, "Put it back", point 3.
- **If it turns out fine:** Take this entry out.

## owon-rear-levels

- **What we do:** The page asks for a measurement before a cable goes on the rear port: pin 2 against pin 5 has to be clearly negative.
- **What isn't known:** Whether every OEL has RS-232 levels there. Ours has. The manual says RS-232, and gives 3.3 V as typical (OWON *OEL15/30/60 Series User Manual*, V1.0.5, p. 23).
- **What settles it:** No step. A report from each other model with what its owner measured.
- **If it turns out fine:** Say on the page which models have it.

## owon-both-ports

- **What we do:** The page says to unplug the load's USB cable while its rear port is used.
- **What isn't known:** Whether the load answers on both, and on which one its own messages come.
- **What settles it:** No step yet. With nothing connected to its input, plug in the USB cable too and read the load's status on the rear port.
- **If it turns out fine:** Take the sentence off the page, and out of the load's section in `src/beamfind/guides/setup.md`.

## owon-oel85

- **What we do:** An OEL85 is only identified. Beamfind shows its input as unknown and refuses to set it or turn it on. It sends a turn-off, but can't confirm it.
- **What isn't known:** Whether an OEL85 answers and does the same as the smaller loads. Nobody has tried one with Beamfind.
- **What settles it:** No step yet. The sheet isn't for an OEL85.
- **If it turns out fine:** Drive it. That's a task of its own, with commands from its own manual, since its panel and its ratings differ. Then `_UNSUPPORTED`, `read_problem`, INSTRUMENTS.md, the page and the load's section in `src/beamfind/guides/setup.md` change.
