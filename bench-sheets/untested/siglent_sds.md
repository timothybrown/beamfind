# Siglent SDS800X HD, 1000X HD, 2000X HD and 2000X Plus (`siglent_sds`)

[How to use this list](README.md). "The sheet" is [scope-sds800xhd.md](../scope-sds800xhd.md). PG is Siglent's *SDS Series Programming Guide*, EN11H. Some of the code is in the class that Rigol's DS1000Z and DHO800 use too.

## sds800-new-recording

- **What we do:** Each new recording comes with a note that nobody has tried this way on a real scope. The notice and the page say that we aren't sure of it.
- **What isn't known:** Whether a recording that Beamfind calls new always is. The scope has a count, but an owner found that it always reads 0. So Beamfind forces a recording, takes the next and compares the two.
- **What settles it:** The sheet, steps 10 to 14, step 12 above all.
- **If it turns out fine:** Take the first half of the doubt out of `unsure` and off the page, and for this scope the first sentence of `UNTRIED` in `scope/uncounted.py`. The comparison stays.

## sds800-read-twice

- **What we do:** Before a new recording Beamfind reads the forced one twice, and calls nothing new if the two reads differ.
- **What isn't known:** Whether a stopped scope always gives the same points for one recording.
- **What settles it:** The sheet, step 10: "different points for one recording" is what the note says if it doesn't.
- **If it turns out fine:** Read it once: take `steady` out of `_reference` and `_judge` in `scope/uncounted.py`. For a long recording that saves the most here, since a million points are 2 MB for each read.

## sds800-waits

- **What we do:** Beamfind sends nothing for 0.6 s after a new time per division, and believes that the scope has stopped only once it has said so for 2 s.
- **What isn't known:** How long these have to be. One owner lost settings for up to 0.5 s after a new time per division. The 2 s are from another make, and nobody has said it of this one.
- **What settles it:** No step yet. Steps 4, 10 and 14 of the sheet can show that these waits are enough, not that shorter ones would be.
- **If it turns out fine:** Shorten `AFTER_TIMEBASE_S`, and `FOLLOWS_S` in `scope/uncounted.py`, which Rigol's two use as well.

## sds800-volts

- **What we do:** The notice and the page say that we aren't sure whether the volts are right at each setting.
- **What isn't known:** Just that. The guide's formula doesn't name the probe's ratio, though its numbers are without it (PG pp. 1032 and 1036). Beamfind multiplies by it, as two owners found.
- **What settles it:** The sheet, steps 6 and 9.
- **If it turns out fine:** Take the second half of the doubt out of `unsure` and off the page.

## sds800-delay-sign

- **What we do:** If the time of the points and the scope's time offset don't fit each other, a recording's note says that its times may be wrong.
- **What isn't known:** Which way the scope counts its delay. The guide has it both ways (PG pp. 687 and 1035 against 1036). Beamfind goes by an owner's SDS814X HD, where above 0 is later.
- **What settles it:** The sheet, step 8.
- **If it turns out fine:** Take `TIMES` and the comparison before it out of `waveform_read`.

## sds800-old-settings

- **What we do:** Each result and the page say that the volts and times can be wrong if a setting was changed since the recording.
- **What isn't known:** Whether the numbers that come with the points are those of the recording or of the settings now.
- **What settles it:** The sheet, step 22.
- **If it turns out fine:** If they're the recording's own, take the second sentence out of `points_are`, and the point off the page.

## sds800-cut-off

- **What we do:** What reaches the edge of the screen counts as cut off, 4 divisions from the middle.
- **What isn't known:** How far beyond the screen the points are still right. The guide doesn't say, and the codes go on for about a quarter of a division.
- **What settles it:** The sheet, step 21.
- **If it turns out fine:** Move the edge in `sample_meaning` out to where the points really end, and correct the page.

## sds800-most-points

- **What we do:** Beamfind reads 1,250,000 points at most, of all channels together, and refuses more. The page says to start with a short recording.
- **What isn't known:** How fast these scopes send their points over USB.
- **What settles it:** The sheet, step 16, with a million points.
- **If it turns out fine:** Raise `most_points` as far as a read's minute allows, with the room that the catalog gives a block, and correct the page.

## sds800-cache-off

- **What we do:** Before each read of the points Beamfind switches the scope's faster reading off (`:WAVeform:ACCelerate OFF`). It doesn't ask whether it was on, or whether it's off now. The page says that nobody has seen what older firmware does with that.
- **What isn't known:** What a scope does with a command that it doesn't know. This one is new in EN11H (PG p. 20), and by Siglent's own notes it came with firmware 1.1.6.2. Nor whether a newer one takes it each time: if it got lost, the points could be those of an older recording.
- **What settles it:** The sheet, step 24, once with firmware before 1.1.6.2 and once with a newer one.
- **If it turns out fine:** Take the last sentence of that point off the page. The command stays.

## sds800-channel-off

- **What we do:** Right before each question about a channel's points, three times for each read, Beamfind asks whether the channel is on.
- **What isn't known:** Whether a question about one that's off switches it on. Somebody read that in the scope's firmware, and nobody has tried it.
- **What settles it:** No step yet. Beamfind never asks for a channel that's off, so it takes a program of its own.
- **If it turns out fine:** Ask once, at the start of `waveform_read`.

## sds800-panel-lock

- **What we do:** After each read of the points Beamfind looks whether the panel is locked, and unlocks it. The page says that this can happen.
- **What isn't known:** Whether these scopes lock their panel at a read. An owner's SDS1204X HD did.
- **What settles it:** The sheet, step 15, with the commands in the report: `:SYSTem:REMote OFF` is among them only if it was locked.
- **If it turns out fine:** Take the look and `STILL_LOCKED` out of `waveform_read`, and the sentence off the page.

## sds800-read-back

- **What we do:** An offset or a trigger level counts as taken if it reads back within a 50th of a division.
- **What isn't known:** How fine the scope's own steps are.
- **What settles it:** No step yet: the sheet sets only round values.
- **If it turns out fine:** Set `codes_per_div` to the steps that were seen.

## sds-usb-ids

- **What we do:** Setup asks a device with `f4ec:1017` or `f4ec:1011` who it is. For another ID of Siglent's it says that this may be an SDS1000X HD or SDS2000X HD, and names the network port.
- **What isn't known:** The IDs of those two series. The others' are from owners' programs.
- **What settles it:** The sheet, step 28.
- **If it turns out fine:** Put the ID into `_SERIES`, and take the sentence out of `unlisted_ids` and off the page once both are known.

## sds-network

- **What we do:** The scope's own network port is marked as not tried, and the page says so.
- **What isn't known:** Whether Beamfind works over it. The data sheets name VXI-11.
- **What settles it:** The sheet, step 28.
- **If it turns out fine:** Take `untried=True` out of `reached_by`, and the sentence off the page.

## sds2000-wavegen

- **What we do:** The status of a 2000X, and each `bench_safe`, name its own generator as an output that Beamfind doesn't switch. It's never asked whether it's on.
- **What isn't known:** Whether a scope without that option answers `C1:OUTPut?` (PG p. 1048). A question without an answer costs the connection.
- **What settles it:** No step yet: it takes a program of its own, on a scope with the option and on one without.
- **If it turns out fine:** Ask it, and send the OFF with a stop.

## sds2000-bits

- **What we do:** Before each read Beamfind asks a 2000X Plus whether it samples with 8 or 10 bits. At 8 it reads one byte a point, else two. If the scope says that a division has fewer than 256 codes, they're taken for codes of one byte.
- **What isn't known:** What the scope says beside the points at 8 bits, and whether the volts are right in both. Another program reads it this way. Nor what a recording gives once the bits were changed after it: Beamfind leaves out points that can't have 10 bits, but a signal cut off throughout, or one read at 8 bits that was taken at 10, could pass with wrong or coarse volts. That program's authors say that a stopped scope doesn't take such a change.
- **What settles it:** The sheet, step 26, and there: does the scope take the change while it's stopped?
- **If it turns out fine:** Take the sentence off the page.
