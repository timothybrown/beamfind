# Tektronix AFG2021 (`tek_afg`)

[How to use this list](README.md). "The sheet" is [generator.md](../generator.md). Our own AFG2021 with firmware 1.1.9 has settled the rest over USB. The last two entries hold for the AFG3021B too, whose driver has [a list of its own](tek_afg3000.md).

## afg2021-links

- **What we do:** The network port and GPIB are marked as not tried. A notice and the pages say so, for the turn-off too, and that you stay near the panel.
- **What isn't known:** Whether Beamfind works over them. An AFG2021 has them only with option GL.
- **What settles it:** The sheet, part 6 for the network port and part 7 for GPIB.
- **If it turns out fine:** Take `untried=True` out of that one in `reached_by`, and correct the generator's page, the bench file's page, INSTRUMENTS.md and README.md.

## afg-panel-over-link

- **What we do:** The page says that nobody knows whether the panel locks while Beamfind uses the network or GPIB, or whether CH1 changes as a connection comes or goes.
- **What isn't known:** Just that. The manuals don't say. Over USB our AFG2021's panel stays free.
- **What settles it:** The sheet, steps 18, 21 and 22 for the network, and step 24 for GPIB.
- **If it turns out fine:** Take both sentences off the page. If the panel does lock, the driver can't go on recording it as free, and `panel_stop` has to say how to unlock it.

## afg-cut-upload

- **What we do:** Over the network or GPIB Beamfind loads a waveform only while CH1 reads off. The page says that a turn-off may get lost after an upload that was cut short.
- **What isn't known:** Whether the generator takes what comes next for the rest of the waveform, also on a new connection.
- **What settles it:** No step yet. The sheet asks people not to try it on purpose, since only the power switch may help then.
- **If it turns out fine:** `_check_edit_memory` needn't look whether there's an `address`. CH1 can then play another shape meanwhile, as over USB. The page's point needs only its last sentence.
