# Siglent SDS1104X-E, SDS1204X-E, SDS1202X-E and SDS1104X-U (`siglent_sds1000xe`)

[How to use this list](README.md). "The sheet" is [scope-sds1000xe.md](../scope-sds1000xe.md). PG is Siglent's *Digital Oscilloscopes Programming Guide*, EN02E. Some of the code is in the class that Rigol's DS1000Z and DHO800 and Siglent's newer scopes use too.

## sds1000xe-delay-sign

- **What we do:** Whenever the trigger isn't in the middle of the screen, the result says that nobody here has checked which way the delay counts, and by how much the times would be off. `offset_s` has that note too.
- **What isn't known:** Whether a `TRDL` above 0 shows what comes before the trigger or after it. The guide says after (PG p. 174). Owners measured before, and Beamfind goes by them. If the guide is right, all times are off by twice the delay.
- **What settles it:** The sheet, step 4. It's the first thing to try.
- **If it turns out fine:** Take `SIGN` and both places that use it out, and the second half of `unsure`.

## sds1000xe-new-recording

- **What we do:** Each new recording comes with a note that nobody has tried this way on a real scope. The notice and the page say that we aren't sure of it.
- **What isn't known:** Whether a recording that Beamfind calls new always is. The scope has a sign of its own (`INR?`), but owners disagree on when it's set. So Beamfind forces a recording, takes the next and compares the two.
- **What settles it:** The sheet, steps 9 to 12.
- **If it turns out fine:** Take the first half of the doubt out of `unsure` and off the page, and for this scope the first sentence of `UNTRIED` in `scope/uncounted.py`. The comparison stays.

## sds1000xe-force

- **What we do:** To force a recording, Beamfind sets the trigger mode to auto and then stops the scope. A forced one comes with a note that it may be parts of two.
- **What isn't known:** Whether a stop in auto leaves the last whole recording, and whether the scope triggers by itself within half a second. The guide has no command to force one.
- **What settles it:** The sheet, step 10: is there a false step in the wave?
- **If it turns out fine:** Nothing to take out for this scope alone. `RAN_ON` is every such scope's.

## sds1000xe-stopped

- **What we do:** On a stopped scope Beamfind refuses a new `record_length` and acquisition mode, and `run` without a trigger mode. Each new recording names the trigger mode from before.
- **What isn't known:** Whether every firmware ignores these two while stopped, and says `STOP` in place of its trigger mode. Three owners' four-channel scopes did.
- **What settles it:** The sheet, step 7.
- **If it turns out otherwise:** If a stopped scope takes them, take `stop_ends_settings` out, with `_check_runs` in `scope/uncounted.py`.

## sds1000xe-points

- **What we do:** Beamfind works out how many points a recording has: 14 divisions of time at the scope's rate. It refuses a recording that has another number.
- **What isn't known:** Whether that always fits. The guide's own question for it (PG p. 36) gets no answer by four owners' reports.
- **What settles it:** The sheet, steps 5, 8 and 14: no channel is left out for a number of points that doesn't fit.
- **If it turns out fine:** Nothing to take out: the check stays.

## sds1000xe-volts

- **What we do:** The page asks to compare the first volts with the screen.
- **What isn't known:** Whether they're right at each setting, and what a read gives when there's no recording. The formula is the guide's (PG p. 248).
- **What settles it:** The sheet, steps 5 and 6.
- **If it turns out fine:** Take the sentence off the page.

## sds1000xe-waits

- **What we do:** Beamfind sends nothing for 0.6 s after a new time per division, and over USB for 0.05 s after each setting.
- **What isn't known:** Whether it needs either. An owner's scope was busy for 0.6 s after a new time, and other programs wait 0.05 s after each setting.
- **What settles it:** No step yet. The sheet can show that these waits are enough, not that shorter ones would be.
- **If it turns out fine:** Shorten `AFTER_TIMEBASE_S` and `AFTER_SET_S`.

## sds1000xe-x-u

- **What we do:** An SDS1104X-U goes by the X-E's commands, with record lengths of its own. Beamfind sends `MSIZ 3.5K`, `35K`, `350K` or `3.5M` with three or four channels on.
- **What isn't known:** Whether the scope takes these four words. The programming guide has only the longer ones (PG p. 33), and the user manual the lengths (UM0101E-E05A p. 45). Its whole `*IDN?` reply, of which we have only the model. Whether USB needs the 48 bytes at a time there too. And one owner's, with firmware 3.2.1.1.5R6, sometimes sent no points at first and then did when asked again: Beamfind leaves the channel out then, and says that the scope has no recording.
- **What settles it:** The sheet, steps 1 to 8, and a call with three channels on that sets `record_length` to 35000.
- **If it turns out fine:** Take the tag out. If it wants other words, correct them in `_SHORTEST` and the catalog.

## sds1000xe-usb-reads

- **What we do:** Over USB Beamfind asks for 48 bytes at a time. A picture is 16,003 reads then, so it gets 120 s, a channel's points get 120 s, and each such call 120 s more than on other scopes. The page says that a picture may take 40 s or more.
- **What isn't known:** How long one read takes: an owner's short questions took 2.5 ms each. And whether newer firmware takes more. Two owners' scopes with 6.1.37R9 lost the link at more, with Linux's own driver.
- **What settles it:** The sheet, steps 3 and 14 over USB, for the 48 and the times. No step tries more.
- **If it turns out fine:** Raise `MOST_AT_ONCE`, or take it out, with a report that names the firmware.

## sds1000xe-usb-ids

- **What we do:** The four-channel scopes are found by `f4ec:ee38`, which other instruments of Siglent's have too, and the SDS1104X-U by `f4ec:1012`. The SDS1202X-E is reached by its network port alone, and the scan says so of `f4ed:ee3a`.
- **What isn't known:** Whether they all have these. They're from owners' programs, the SDS1104X-U's from one alone.
- **What settles it:** The sheet, step 17, with the line of `lsusb`.
- **If it turns out fine:** Take the tag out. USB for the SDS1202X-E needs a second vendor ID, which a scope's driver can't have yet.

## sds1000xe-network

- **What we do:** Over the network port each result says that nobody has tried it.
- **What isn't known:** Whether everything works there. Owners' programs use this port. With one firmware (6.1.37R17) an owner's scope misread a setting when the next message came in the same packet, on another port than the one that Beamfind uses.
- **What settles it:** The sheet over the network port, steps 1 to 8.
- **If it turns out fine:** Take `untried=True` out of `reached_by`, and the sentence off the page.

## sds1000xe-most-points

- **What we do:** Beamfind reads 1,250,000 points at most, of all channels together, and refuses more.
- **What isn't known:** Whether these scopes send more without trouble, and how fast. The limit is that of the others.
- **What settles it:** The sheet, step 14, with the time that it took.
- **If it turns out fine:** Raise `most_points`, if anybody needs more.

## sds1000xe-old-settings

- **What we do:** Each recording has a note that its volts and times can be wrong if a setting was changed since.
- **What isn't known:** Whether a stopped scope gives its settings of now or those of its recording.
- **What settles it:** The sheet, step 15.
- **If it turns out fine:** Take that sentence out of `points_are` and off the page.

## sds1000xe-cut-off

- **What we do:** What's at the screen's edge or beyond counts as cut off.
- **What isn't known:** How far beyond the screen the points are right. The codes go a division further on each side.
- **What settles it:** The sheet, step 16.
- **If it turns out fine:** Move the edge in `sample_meaning`.

## sds1000xe-picture

- **What we do:** Beamfind makes a PNG of the scope's bitmap, and calls the picture broken if the bitmap isn't of a kind that it knows.
- **What isn't known:** Whether every firmware sends 16 bits a point, as one owner's did.
- **What settles it:** The sheet, step 3.
- **If it turns out fine:** Take the tag out.
