# UsbGpib, a GPIB adapter on USB (`usbgpib`)

[How to use this list](README.md). It isn't an instrument but a way to one: the adapter of XyphroLabs, from [github.com/xyphro/UsbGpib](https://github.com/xyphro/UsbGpib). Nobody has tried Beamfind with a real one yet. The link was written from the source of firmware V2.6 and of Linux's `usbtmc` driver. That source has also run with Beamfind on a computer, with a pretend chip and a pretend instrument.

## usbgpib-abort

- **What we do:** Before the first question, and after anything that didn't come in time, we send an abort, wait 0.25 seconds and ask for the firmware's version, up to three times. Three errors that Linux reports for that abort don't count.
- **What isn't known:** How long a real adapter takes, which error comes back, and what's left of a reply that begins just then.
- **What settles it:** With an HP 34401A, a measurement that takes longer than Beamfind waits, then the next one: it has to be a new one.
- **If it turns out fine:** Take the tags out, and settle the simulator's entry.

## usbgpib-own-commands

- **What we do:** Each message is followed by an "indicator pulse" and `!ver?`, 2 milliseconds later. The version that comes back shows that the instrument took the message. If none comes in 3 seconds, an abort ends the message.
- **What isn't known:** Whether 2 milliseconds are always enough on a real adapter. If not, `!ver?` would go to the instrument, which would note an error.
- **What settles it:** A few hundred questions in a row, with no error in the instrument's list.
- **If it turns out fine:** Take the tags out, and settle the simulator's entry.

## usbgpib-off

- **What we do:** An adapter that's gone from USB counts as an instrument that's switched off, since it's there only while its instrument is on.
- **What isn't known:** Whether it always goes, also in the middle of a reply.
- **What settles it:** Switch the instrument off while Beamfind waits for a slow reading, then on again.
- **If it turns out fine:** Take the tag out, and settle the simulator's entry.

## usbgpib-service-request

- **What we do:** Nothing. The adapter polls an instrument that asks for service, by itself. In the middle of a long reply that ends the reply, and Beamfind reports a transfer that broke off.
- **What isn't known:** Whether an instrument ever does so while Beamfind uses it. Beamfind never switches such requests on.
- **What settles it:** Many recordings in a row from a TDS.
- **If it turns out fine:** Take the tag out.

## usbgpib-instruments

- **What we do:** An HP 3488A, an HP 34401A and a TDS 540C, 754C or 784C can be behind a UsbGpib, one on each adapter, with nothing else on it.
- **What isn't known:** Whether they work as they should there, whether a long recording comes in the time that Beamfind allows (about 90 kB/s), and whether the adapter always finds it as it's switched on. A change for some slow old instruments is still open in the adapter's project (117).
- **What settles it:** [The 3488A's own sheet](../hp3488a.md), for the 34401A [the short version of its own](../meter34401a.md), and for a TDS [the scope's](../scope-tds.md).
- **If it turns out fine:** Take `untried=True` out of the driver's link, and the tag.
