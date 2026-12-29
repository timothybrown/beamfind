# Keysight 34461A (`keysight34461a`)

[How to use this list](README.md). "The sheet" is [meter34461a.md](../meter34461a.md). The pages are those of Keysight's *Truevolt Series Operating and Service Guide*, 34460-90901, Edition 13. Some of the code is in the class that the HP 34401A's driver uses too.

## k34461a-no-current

- **What we do:** Beamfind has no command that selects current. While the meter is in current, it sends no setting, starts no measurement and doesn't give the panel back.
- **What isn't known:** Whether a circuit in an amps jack stays closed when the function, the range or the control changes. The guide doesn't say.
- **What settles it:** No step yet. It takes a circuit made for it and a scope, as the sheet says after step 12.
- **If it turns out fine:** Take the doubt out of `unsure` and off the page, and let the panel go back in current too. Measuring current can then be built. That's a task of its own: `fluke45.py` shows how a meter asks before it changes a current path, and CLAUDE.md has a rule on this meter that would change.

## k34461a-panel-back

- **What we do:** Beamfind gives the panel back after each call, also after one that only read. That clears the readings stored in the meter. When it has connected, a note says that the panel may be in remote.
- **What isn't known:** Whether a question alone puts the meter in remote. The guide says so only of its two larger sisters (p. 81).
- **What settles it:** The sheet, step 10. In current Beamfind only asks and doesn't give the panel back, so the keys show it.
- **If it turns out fine:** If the keys still react, a call that only read needn't give this meter's panel back, and its stored readings stay. `connection_notes` and the page's points on that go.

## k34461a-usb-clear

- **What we do:** Beamfind never clears the meter's USB connection. After a lost reply the next call opens a new one.
- **What isn't known:** What a clear does to this meter, and whether it's back in step after a lost reply without one.
- **What settles it:** No step yet. Beamfind is barred from clearing it, so it takes a program of its own.
- **If it turns out fine:** A recovery that clears can be built. `check_driver` wants `no_class_requests` on every model from its manual, so that rule would change too. It's only worth it if replies do get lost.

## k34461a-usb-id

- **What we do:** Beamfind looks for the meter under the USB ID `2a8d:1301`. It names an older Agilent one under `0957:1a07`, and doesn't use it.
- **What isn't known:** Whether these are right. The guide has no USB ID. Several projects on GitHub use the first for a 34461A.
- **What settles it:** The sheet, step 1, over USB: with another ID the meter isn't found. For an older Agilent one, what `bench_scan` shows.
- **If it turns out fine:** Take "Its USB ID is inferred" out of INSTRUMENTS.md, and the comment on `ROWS`. To use the older one, the driver has to take a second maker's ID.

## k34461a-last-unit

- **What we do:** Beamfind gives the meter's last reading (`latest`) only if its unit is one that we'd expect for the function, or dB or dBm with those on. Otherwise it refuses it and says to take a fresh one.
- **What isn't known:** How the meter spells its units. The guide shows only `VDC` (p. 252). We also don't know what it gives with dB or dBm on: if that's still volts, `latest` is refused then.
- **What settles it:** The sheet, step 3.
- **If it turns out fine:** Cut `_LAST_UNITS` in `_scpi_meter.py` down to what a real one gave, once the other meter's list has settled it too.

## k34461a-network

- **What we do:** The meter's own network port is marked as not tried, and the page says that this way is from the manual.
- **What isn't known:** Whether Beamfind works over it, also after a pulled cable, a power cycle and a long break.
- **What settles it:** The sheet, steps 13 to 17.
- **If it turns out fine:** Take `untried=True` out of `reached_by`, and the sentence off the page.
