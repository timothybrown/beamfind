# Rigol DHO800 and DHO900 (`rigol_dho800`)

[How to use this list](README.md). "The sheet" is [scope-dho800.md](../scope-dho800.md). PG is Rigol's *DHO800/DHO900 Programming Guide*, PGA39106-1110. Some of the code is in classes that the DS1000Z and the SDS800X HD use too.

## dho800-new-recording

- **What we do:** Each new recording comes with a note that nobody has tried this way on a real scope. The notice and the page say that we aren't sure of it.
- **What isn't known:** Whether a recording that Beamfind calls new always is. The scope has no count, so Beamfind forces one, takes the next and compares the two.
- **What settles it:** The sheet, steps 9 to 13, and "A Stop in the wait" after the report.
- **If it turns out fine:** Take the first half of the doubt out of `unsure` and off the page, and for this scope the first sentence of `UNTRIED` in `scope/uncounted.py`. The comparison stays: nothing that the scope says could take its place.

## dho800-read-twice

- **What we do:** Before a new recording Beamfind reads the forced one twice, and calls nothing new if the two reads differ.
- **What isn't known:** Whether a stopped scope always gives the same points for one recording.
- **What settles it:** The sheet, step 9: "different points for one recording" is what the note says if it doesn't.
- **If it turns out fine:** Read it once: take `steady` out of `_reference` and `_judge` in `scope/uncounted.py`.

## dho800-average

- **What we do:** With average on, Beamfind refuses a new recording, and the page says why. What's on the screen can still be read.
- **What isn't known:** Whether the scope begins a new average with each Single. If it goes on with the old one, a new recording would be a mix of the one that Beamfind forced and the real one.
- **What settles it:** No step yet, since Beamfind refuses it. It takes a program of its own: average 16 on a flat line, a Single and a force, then a Single that one step triggers. The step has its full height if the average began anew.
- **If it turns out fine:** Take `average` out of `_reference` in `scope/uncounted.py`, and the sentence off the page.

## dho800-usb-reads

- **What we do:** Over USB Beamfind asks for 16,384 bytes at a time at most. The notice and the page say that we aren't sure how well the scope holds up there.
- **What isn't known:** Whether the link holds with that, for a picture above all. One owner's DHO804 lost it after a request for more than 24,564 bytes, until it was plugged in again.
- **What settles it:** The sheet, "Pictures over USB" after the report.
- **If it turns out fine:** Take the second half of the doubt out of `unsure` and off the page. Leave `MOST_AT_ONCE`: more would gain little, and trying it can cost the link.

## dho800-waits

- **What we do:** Beamfind waits 1.5 s before each Single, and believes that the scope has stopped only once it has said so for 2 s. So a recording takes about 7 s at least.
- **What isn't known:** How long these have to be. One owner's scope began a Single again if it came right after a setting, and at 0.1 s a division it said STOP for 0.3 s in the middle of a recording.
- **What settles it:** No step yet. Steps 9 and 12 of the sheet can show that these waits are enough, not that shorter ones would be.
- **If it turns out fine:** Shorten `SETTLES_S`, and `FOLLOWS_S` in `scope/uncounted.py`, which the other two scopes use as well. Then correct the seconds on the page.

## dho800-normal-mode

- **What we do:** Before each Single Beamfind sets the trigger mode to normal. It stays so afterwards, and the result says it if it was auto.
- **What isn't known:** Whether a Single in auto ends without a trigger on every one of these scopes. One owner's DHO804 did, within a second.
- **What settles it:** The sheet, step 22. The key there does the same as Beamfind's command (PG p. 13).
- **If it turns out fine:** If the scope waits, leave its mode alone: `single` then only waits and sends the Single, and `SET_TO_NORMAL` and the page's point go.

## dho800-screen-only

- **What we do:** Beamfind reads only the 1,000 points of the screen, and refuses `points="memory"`.
- **What isn't known:** Whether the memory's points come under the right channel's name. One owner got the wrong one while CH1 or CH4 was off.
- **What settles it:** No step yet. Beamfind can't read the memory, so it takes a program of its own, with a different signal on each channel.
- **If it turns out fine:** Reading the memory can be built. That's a task of its own, and `siglent_sds.py` shows how a family gives the scope's own samples.

## dho800-roll

- **What we do:** From 50 ms a division on, Beamfind takes the scope to be in roll mode if it may roll by itself, and refuses a new recording.
- **What isn't known:** Whether it always rolls there, and whether it says so when it's asked for its time mode. The guide gives only the time from which it does (PG p. 297). One owner's DHO804 did both.
- **What settles it:** The sheet, step 13.
- **If it turns out fine:** If it answers `ROLL`, `_time_mode` needs neither the switch nor the time per division for that any more. The refusal stays.

## dho800-byte-order

- **What we do:** A channel is left out if its reference isn't one that two bytes with the low one first would have.
- **What isn't known:** Which byte comes first, and what the reference is. The guide says neither. Owners found the low one, and 32768.
- **What settles it:** The sheet, steps 5, 6 and 8.
- **If it turns out fine:** Take the look at the reference out of `_doubt`. The look at the offset stays, for a second shift that somebody made at the panel.

## dho800-clipped

- **What we do:** The 16 highest codes all count as cut off, and so does the lowest one.
- **What isn't known:** Which code a point above the screen's range gets. One owner found the last one, and with the scope's 12 bits at the left end of 16 that would be 15 lower.
- **What settles it:** The sheet, step 19, if the wave leaves the range there: `clipped` isn't 0 then.
- **If it turns out fine:** Put the codes that were seen in `rails`.

## dho800-read-back

- **What we do:** An offset or a trigger level counts as taken if it reads back within a 50th of a division, and `"auto"` for the record length if any number comes back.
- **What isn't known:** How fine the scope's own steps are, and what it answers while the length is automatic. One owner's gave a number then.
- **What settles it:** For the length, the sheet, step 17. For the steps no step yet: the sheet sets only round values.
- **If it turns out fine:** Set `codes_per_div` to the steps that were seen. If the scope answers `AUTO`, set `auto_reads_as_a_number` to False, so that a number means that it wasn't taken.

## dho800-stopped-time

- **What we do:** A call that sets the time and also starts a stopped scope starts it first. The page says that a stopped one may not take a much shorter time per division.
- **What isn't known:** Whether these scopes do that. One owner's, stopped at 1 ms a division, took 4 µs in place of 2 µs.
- **What settles it:** The sheet, step 20.
- **If it turns out fine:** If it's taken while the scope is stopped, set `stopped_keeps_its_time` to False and take the point off the page. No other scope sets it, so the class can lose it too.

## dho800-dho900-usb-id

- **What we do:** Beamfind looks for a DHO900 under the DHO800's USB ID. The page says what to do if it doesn't find one.
- **What isn't known:** The DHO900's own ID. Rigol's guide has none. Ours was seen on a DHO804 and a DHO814, and one program for the DHO900 has `044c`, without saying that anybody saw it.
- **What settles it:** The sheet, step 1, with a DHO900 on USB.
- **If it turns out fine:** Take the paragraph off the page. If it's another ID, give those rows their own `pid`, and correct INSTRUMENTS.md.

## dho824

- **What we do:** A DHO824 is taken like any other DHO800, with the family's USB ID and time per division. The page says that only the Chinese edition of Rigol's guide has it.
- **What isn't known:** Its USB ID, and its fastest time per division, which the guide leaves open (PG p. 292). Some owners put its firmware on a DHO804, which then presumably calls itself DHO824. Beamfind can't tell.
- **What settles it:** The sheet, step 1, with a real DHO824 on USB, and its fastest time as the panel shows it.
- **If it turns out fine:** Take the tag out. If it's another USB ID, give that row its own `pid`, and correct INSTRUMENTS.md.

## dho800-network

- **What we do:** The scope's own network port is marked as not tried, and the page says so.
- **What isn't known:** Whether Beamfind works over it. Owners' own programs do, over the same protocol.
- **What settles it:** No step yet: the sheet is for USB.
- **If it turns out fine:** Take `untried=True` out of `reached_by`, and the sentence off the page.

## dho800-generator

- **What we do:** An S model has a driver of its own, `rigol_dho800_s`. A turn-off sends an OFF for the Bode plot and then one for the generator's output, and off means that both read off. Each result says that nobody has checked it on a real scope, and the page says to look at the scope too.
- **What isn't known:** Whether the scope carries out an OFF at any time, also while it waits for a trigger. Whether the end of a Bode plot leaves the output as it was before, and whether the output's own OFF would end one. Whether the scope answers the question about the Bode plot while that's closed: if it doesn't, no turn-off reads off, and Beamfind refuses every other call on that scope. And whether a turn-off gets through after an answer that came too late: it opens up to six connections, and never clears one, since an owner's scope lost its next answer after a clear. `DHO924S` as a name comes from owners' programs, `DHO914S` from the guide alone.
- **What settles it:** For the names, that setup could add an S model at all. For the rest the sheet, steps 23 to 25.
- **If it turns out fine:** Take `UNCHECKED` out of `scope/with_generator.py`, once the other family is settled too, and the sentence off the page.

## dho800-generator-volts

- **What we do:** The page says that an open output may have twice the volts that the scope shows.
- **What isn't known:** Whether the volts are for an open output or for 50 Ω. Neither the guide nor the data sheet says so.
- **What settles it:** The sheet, step 23.
- **If it turns out fine:** Put on the page what the volts are for.

## dho800-answers-in-time

- **What we do:** On an S model, an answer with points may take 5 s and one with a picture 10 s, in place of 30 s, since a turn-off waits for it. After that the connection counts as lost.
- **What isn't known:** How long a real scope takes. We expect well under a second for the points, and a few for a picture.
- **What settles it:** The sheet, the pictures over USB at its end.
- **If it turns out fine:** Shorten both to a little more than what was seen. If a picture took longer than 10 s, give it that.
